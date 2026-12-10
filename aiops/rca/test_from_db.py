from __future__ import annotations

from unittest.mock import patch

import pytest

from aiops.core import store
from aiops.rca import dependency_graph
from aiops.rca import culprit_rank


def _detection_rows():
    rows = []
    for ts, values in ((900.0, (("orders", 0.9, 1.0), ("front-end", 0.2, 0.0))),
                       (915.0, (("orders", 0.1, 0.0), ("front-end", 0.3, 0.0)))):
        for service, score, flag in values:
            rows.extend((
                {"ts": ts, "module": "detect", "service": service,
                 "kind": "anomaly_score", "value": score},
                {"ts": ts, "module": "detect", "service": service,
                 "kind": "anomaly_flag", "value": flag},
            ))
    return rows


def _mock_recent(rows):
    def recent(module, kind, service=None, since=0.0):
        return [row for row in rows if row["module"] == module and row["kind"] == kind]
    return recent


def test_load_detection_window_pairs_real_store_records_and_uses_flagged_timestamps():
    rows = _detection_rows()
    with patch.object(store, "recent", side_effect=_mock_recent(rows)) as recent:
        groups, counts, since, end = culprit_rank.load_detection_window(15, now=1000.0)

    assert list(groups) == [900.0]
    assert groups[900.0] == {"orders": 0.9, "front-end": 0.2}
    assert counts == {"anomaly_score": 4, "anomaly_flag": 4}
    assert (since, end) == (100.0, 1000.0)
    assert recent.call_count == 2


def test_missing_and_incomplete_detection_data_fail_loudly():
    with patch.object(store, "recent", return_value=[]):
        with pytest.raises(RuntimeError, match="no detection records"):
            culprit_rank.load_detection_window(15, now=1000.0)

    rows = _detection_rows()[:-1]
    with patch.object(store, "recent", side_effect=_mock_recent(rows)):
        with pytest.raises(RuntimeError, match="incomplete detection score/flag pairs"):
            culprit_rank.load_detection_window(15, now=1000.0)


def test_invalid_detection_records_are_rejected():
    rows = _detection_rows()
    rows[0] = {**rows[0], "value": float("nan")}
    with patch.object(store, "recent", side_effect=_mock_recent(rows)):
        with pytest.raises(ValueError, match="invalid anomaly_score"):
            culprit_rank.load_detection_window(15, now=1000.0)


def test_rca_rows_keep_source_timestamp_and_contract_metadata():
    rows = culprit_rank.build_rca_rows(
        {900.0: {"orders": 0.9, "front-end": 0.2}},
        graph_edges=[("front-end", "orders")],
    )

    assert rows[0]["service"] == "orders"
    assert all(row["ts"] == 900.0 for row in rows)
    assert all(row["module"] == "rca" and row["kind"] == "culprit_rank" for row in rows)
    assert rows[0]["meta"] == {
        "score": 0.9,
        "incident_id": "detect-900000",
        "graph_edges": [["front-end", "orders"]],
        # M3.1: every row states where its graph came from.
        "graph_source": "static",
    }
    assert store.normalize(rows)


def test_database_execution_writes_reconstructed_rows_idempotently():
    rows = _detection_rows()
    with patch.object(store, "recent", side_effect=_mock_recent(rows)), \
         patch.object(store, "write_idempotent", return_value=7) as write:
        result = culprit_rank.run_from_db(15, now=1000.0)

    assert result["score_records"] == result["flag_records"] == 4
    assert result["active_timestamps"] == 1
    assert result["output_rows"] == 7
    assert result["inserted_rows"] == 7
    persisted = write.call_args.args[0]
    assert {row["ts"] for row in persisted} == {900.0}
    assert {row["service"] for row in persisted} == {
        "orders", "front-end", "carts", "catalogue", "queue-master", "shipping", "user"
    }


def test_store_idempotent_writer_uses_unique_key_and_skips_replays():
    inserted = set()

    class Cursor:
        rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def executemany(self, sql, rows):
            assert "ON CONFLICT (ts, module, service, kind) DO NOTHING" in sql
            self.rowcount = 0
            for row in rows:
                key = (row[0], row[1], row[2], row[3])
                if key not in inserted:
                    inserted.add(key)
                    self.rowcount += 1

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return Cursor()

    output = culprit_rank.build_rca_rows(
        {900.0: {"orders": 0.9, "front-end": 0.2}},
        graph_edges=[("front-end", "orders")],
    )
    with patch.object(store, "_connect", side_effect=Connection):
        assert store.write_idempotent(output) == 2
        assert store.write_idempotent(output) == 0
    assert len(inserted) == 2


def test_from_db_cli_and_existing_selftests_remain_available():
    result = {
        "score_records": 2, "flag_records": 2, "active_timestamps": 1,
        "output_rows": 2, "inserted_rows": 2, "since": 100.0, "until": 1000.0,
    }
    with patch.object(culprit_rank, "run_from_db", return_value=result) as run:
        assert culprit_rank._db_main(["--from-db", "--window-min", "7"]) == 0
    run.assert_called_once_with(7)

    culprit_rank._selftest()
    dependency_graph._selftest()
