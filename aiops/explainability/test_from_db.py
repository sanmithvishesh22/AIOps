from __future__ import annotations

import copy
from unittest.mock import patch

import pytest

from aiops.core import store
from aiops.explainability import attribution
from aiops.explainability import from_db
from aiops.explainability import summary
from aiops.explainability.__main__ import main


SOURCE_TS = 1_000_000.0
SERVICE = "catalogue"
INCIDENT_ID = f"detect-{int(SOURCE_TS * 1000)}"


def _features(ts, service=SERVICE, base=0.0):
    return [
        {"ts": ts, "module": "ingest", "service": service,
         "kind": name, "value": base + i + 1, "meta": None}
        for i, name in enumerate(from_db.FEATURES)
    ]


def _dataset(baseline_count=22):
    rows = []
    lower = SOURCE_TS - from_db.BASELINE_SECONDS
    for i in range(baseline_count):
        ts = lower + i * 3000.0
        rows.extend(_features(ts, base=float(i)))
        rows.extend((
            {"ts": ts, "module": "detect", "service": SERVICE,
             "kind": "anomaly_score", "value": 0.1},
            {"ts": ts, "module": "detect", "service": SERVICE,
             "kind": "anomaly_flag", "value": 0.0},
        ))
    rows.extend(_features(SOURCE_TS, base=100.0))
    rows.extend((
        {"ts": SOURCE_TS, "module": "detect", "service": SERVICE,
         "kind": "anomaly_score", "value": 0.95},
        {"ts": SOURCE_TS, "module": "detect", "service": SERVICE,
         "kind": "anomaly_flag", "value": 1.0},
        {"ts": SOURCE_TS, "module": "rca", "service": SERVICE,
         "kind": "culprit_rank", "value": 1,
         "meta": {"incident_id": INCIDENT_ID, "score": 1.2, "graph_edges": []}},
    ))
    return rows


def _recent_for(rows):
    def recent(module, kind, service=None, since=0.0):
        return [
            row for row in rows
            if row.get("module") == module and row.get("kind") == kind
            and float(row.get("ts", float("-inf"))) >= since
            and (service is None or row.get("service") == service)
        ]
    return recent


def _run(rows):
    with patch.object(store, "recent", side_effect=_recent_for(rows)), \
         patch.object(store, "write_idempotent", side_effect=lambda output: len(output)):
        return from_db.run_from_db(window_min=60, now=SOURCE_TS + 30.0)


def test_complete_vector_uses_exact_detection_rca_and_ingest_keys():
    rows = _dataset()
    captured = []
    with patch.object(store, "recent", side_effect=_recent_for(rows)), \
         patch.object(store, "write_idempotent", side_effect=lambda output: captured.extend(output) or len(output)):
        result = from_db.run_from_db(window_min=60, now=SOURCE_TS + 30.0)

    assert result["flagged_pairs"] == 1
    assert result["output_rows"] == result["inserted_rows"] == 1
    row = captured[0]
    assert (row["ts"], row["module"], row["service"], row["kind"]) == (
        SOURCE_TS, "explain", SERVICE, "attribution"
    )
    assert row["meta"]["target_module"] == "detect"
    assert row["meta"]["incident_id"] == INCIDENT_ID
    assert row["meta"]["method"] == "feature_deviation"
    assert set(row["meta"]["attributions"]) == set(from_db.FEATURES)
    assert "shap" not in row["meta"]
    assert row["value"] == max(row["meta"]["attributions"].values())


@pytest.mark.parametrize("feature", from_db.FEATURES)
def test_each_missing_feature_is_omitted(feature):
    rows = _dataset()
    target = next(row for row in rows if row.get("ts") == SOURCE_TS
                  and row.get("service") == SERVICE and row.get("kind") == feature)
    rows.remove(target)
    result = _run(rows)
    assert result["output_rows"] == 0
    assert result["omitted"][f"missing_feature_{feature}"] == 1


@pytest.mark.parametrize("bad_value", [None, float("nan"), float("inf"), float("-inf")])
def test_null_or_nonfinite_feature_is_omitted(bad_value):
    rows = _dataset()
    target = next(row for row in rows if row.get("ts") == SOURCE_TS
                  and row.get("service") == SERVICE and row.get("kind") == "p95_ms")
    target["value"] = bad_value
    result = _run(rows)
    assert result["output_rows"] == 0
    assert result["omitted"]["invalid_feature_value"] == 1


def test_duplicate_feature_record_is_omitted():
    rows = _dataset()
    target = next(row for row in rows if row.get("ts") == SOURCE_TS
                  and row.get("service") == SERVICE and row.get("kind") == "cpu")
    rows.append(copy.deepcopy(target))
    result = _run(rows)
    assert result["omitted"]["duplicate_feature_record"] == 1
    assert result["output_rows"] == 0


@pytest.mark.parametrize(
    "remove_kind,reason",
    [("anomaly_score", "missing_detection_score"),
     ("anomaly_flag", "missing_detection_flag")],
)
def test_missing_detection_pair_member_is_omitted(remove_kind, reason):
    rows = _dataset()
    rows = [row for row in rows if not (
        row.get("ts") == SOURCE_TS and row.get("service") == SERVICE
        and row.get("module") == "detect" and row.get("kind") == remove_kind
    )]
    result = _run(rows)
    assert result["omitted"][reason] == 1
    assert result["output_rows"] == 0


@pytest.mark.parametrize(
    "kind,value,reason",
    [("anomaly_score", 1.1, "invalid_detection_score"),
     ("anomaly_flag", 2.0, "invalid_detection_flag")],
)
def test_invalid_detection_values_are_omitted(kind, value, reason):
    rows = _dataset()
    target = next(row for row in rows if row.get("ts") == SOURCE_TS
                  and row.get("service") == SERVICE and row.get("kind") == kind)
    target["value"] = value
    result = _run(rows)
    assert result["omitted"][reason] == 1
    assert result["output_rows"] == 0


def test_missing_rca_or_mismatched_incident_ids_are_omitted():
    rows = _dataset()
    rows = [row for row in rows if not (
        row.get("ts") == SOURCE_TS and row.get("module") == "rca"
    )]
    result = _run(rows)
    assert result["omitted"]["missing_rca_record"] == 1

    rows = _dataset()
    rows.append({"ts": SOURCE_TS, "module": "rca", "service": "front-end",
                 "kind": "culprit_rank", "value": 2,
                 "meta": {"incident_id": "different-incident"}})
    result = _run(rows)
    assert result["omitted"]["inconsistent_incident_id"] == 1


@pytest.mark.parametrize("mismatch", ["timestamp", "service"])
def test_feature_matching_is_exact(mismatch):
    rows = _dataset()
    target = next(row for row in rows if row.get("ts") == SOURCE_TS
                  and row.get("service") == SERVICE and row.get("kind") == "mem")
    target["ts" if mismatch == "timestamp" else "service"] += 0.001 if mismatch == "timestamp" else "-other"
    result = _run(rows)
    assert result["output_rows"] == 0
    assert result["omitted"]["missing_feature_mem"] == 1


def test_baseline_uses_median_and_half_open_24h_interval():
    rows = _dataset(baseline_count=22)
    values, errors, _ = from_db._index_feature_rows(
        [row for row in rows if row.get("module") == "ingest"]
    )
    scores, score_errors, _ = from_db._index_numeric_rows(
        [row for row in rows if row.get("module") == "detect" and row.get("kind") == "anomaly_score"],
        "detect", "anomaly_score", lambda v: 0.0 <= v <= 1.0,
    )
    flags, flag_errors, _ = from_db._index_numeric_rows(
        [row for row in rows if row.get("module") == "detect" and row.get("kind") == "anomaly_flag"],
        "detect", "anomaly_flag", lambda v: v in (0.0, 1.0),
    )
    baseline, count = from_db._baseline_for_service(
        SERVICE, SOURCE_TS, values, errors, scores, score_errors,
        flags, flag_errors, {SOURCE_TS},
    )
    assert count == 22
    # Values are 1..22 per feature; the median of 22 values is 11.5+i.
    assert baseline == {name: 11.5 + i for i, name in enumerate(from_db.FEATURES)}


def test_baseline_includes_lower_boundary_and_excludes_source_timestamp():
    lower = SOURCE_TS - from_db.BASELINE_SECONDS
    vectors = {}
    scores, flags = {}, {}
    for i in range(20):
        ts = lower + i * 1000.0
        key = (ts, SERVICE)
        vectors[key] = {name: float(i) for name in from_db.FEATURES}
        scores[key], flags[key] = 0.1, 0.0
    upper_key = (SOURCE_TS, SERVICE)
    vectors[upper_key] = {name: 999.0 for name in from_db.FEATURES}
    scores[upper_key], flags[upper_key] = 0.1, 0.0
    baseline, count = from_db._baseline_for_service(
        SERVICE, SOURCE_TS, vectors, {}, scores, {}, flags, {}, set()
    )
    assert count == 20
    assert baseline == {name: 9.5 for name in from_db.FEATURES}


def test_baseline_excludes_any_flagged_timestamp_and_requires_20_samples():
    rows = _dataset(baseline_count=21)
    lower = SOURCE_TS - from_db.BASELINE_SECONDS
    flagged_ts = lower + 5 * 3000.0
    rows.extend((
        {"ts": flagged_ts, "module": "detect", "service": "other",
         "kind": "anomaly_score", "value": 0.9},
        {"ts": flagged_ts, "module": "detect", "service": "other",
         "kind": "anomaly_flag", "value": 1.0},
    ))
    result = _run(rows)
    assert result["baseline_samples_min"] == 20
    assert result["output_rows"] == 1

    rows = _dataset(baseline_count=19)
    result = _run(rows)
    assert result["omitted"]["insufficient_baseline_history"] == 1
    assert result["output_rows"] == 0


def test_zero_baseline_and_zero_deviations_are_valid_and_ordered():
    zero = {feature: 0.0 for feature in from_db.FEATURES}
    row = attribution.build_attribution("orders", zero, zero, ts=SOURCE_TS)
    assert list(row["meta"]["attributions"]) == from_db.FEATURES
    assert set(row["meta"]["attributions"].values()) == {0.0}
    assert row["value"] == 0.0

    one = {feature: 0.0 for feature in from_db.FEATURES}
    one["cpu"] = 5.0
    row = attribution.build_attribution("orders", one, zero, ts=SOURCE_TS)
    assert row["meta"]["attributions"]["cpu"] == 1.0
    assert row["value"] == 1.0


def test_replay_is_idempotent_and_attribution_repeatable():
    rows = _dataset()
    inserted_keys = set()
    batches = []

    class Cursor:
        rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def executemany(self, sql, values):
            assert "ON CONFLICT (ts, module, service, kind) DO NOTHING" in sql
            values = list(values)
            batches.append(values)
            self.rowcount = 0
            for value in values:
                key = (value[0], value[1], value[2], value[3])
                if key not in inserted_keys:
                    inserted_keys.add(key)
                    self.rowcount += 1

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return Cursor()

    with patch.object(store, "recent", side_effect=_recent_for(rows)), \
         patch.object(store, "_connect", side_effect=Connection):
        first = from_db.run_from_db(window_min=60, now=SOURCE_TS + 30.0)
        second = from_db.run_from_db(window_min=60, now=SOURCE_TS + 30.0)
    assert first["inserted_rows"] == 1
    assert second["inserted_rows"] == 0
    assert first["output_rows"] == second["output_rows"] == 1
    assert first["omitted"] == second["omitted"]
    assert batches[0] == batches[1]


def test_selftests_and_example_cli_remain_available(capsys):
    assert main(["--selftest"]) == 0
    output = capsys.readouterr().out
    assert "attribution selftest OK" in output
    assert "summary selftest OK" in output

    assert main([]) == 0
    assert "--selftest" in capsys.readouterr().out
    attribution._selftest()
    summary._selftest()


def test_from_db_cli_reports_real_execution_summary(capsys):
    result = {
        "source_since": SOURCE_TS - 60, "source_until": SOURCE_TS,
        "score_records": 1, "flag_records": 1, "rca_records": 1,
        "feature_records": 6, "baseline_score_records": 20,
        "baseline_flag_records": 20, "flagged_pairs": 1, "output_rows": 1,
        "inserted_rows": 1, "baseline_samples_min": 20,
        "baseline_since": SOURCE_TS - from_db.BASELINE_SECONDS,
        "omitted": {"missing_rca_record": 2},
    }
    with patch.object(from_db, "run_from_db", return_value=result):
        assert main(["--from-db", "--window-min", "5"]) == 0
    output = capsys.readouterr().out
    assert "scores=1 flags=1 RCA=1 features=6 flagged_pairs=1" in output
    assert "Omitted missing_rca_record: 2" in output


def test_from_db_cli_reports_database_failure_on_stderr(capsys):
    with patch.object(from_db, "run_from_db", side_effect=OSError("offline")):
        assert main(["--from-db"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Explainability database run failed: OSError: offline" in captured.err
