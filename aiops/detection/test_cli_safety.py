from __future__ import annotations

import pandas as pd

from aiops.core import store
from aiops.detection import __main__ as detection_cli


EXAMPLE_ROWS = [
    {
        "ts": 123.0,
        "module": "detect",
        "service": "orders",
        "kind": "anomaly_score",
        "value": 0.25,
        "meta": {"detector": "iforest", "threshold": 0.8, "features": detection_cli.FEATURES},
    },
    {
        "ts": 123.0,
        "module": "detect",
        "service": "orders",
        "kind": "anomaly_flag",
        "value": 0.0,
        "meta": {"detector": "iforest", "threshold": 0.8, "features": detection_cli.FEATURES},
    },
]


def test_default_example_does_not_write_fixture_rows(monkeypatch, capsys):
    monkeypatch.setattr(detection_cli, "detect", lambda frame, threshold: EXAMPLE_ROWS)
    monkeypatch.setattr(store, "write", lambda rows: (_ for _ in ()).throw(AssertionError("write called")))
    monkeypatch.setattr(store, "write_idempotent", lambda rows: (_ for _ in ()).throw(AssertionError("idempotent write called")))

    assert detection_cli.main([]) == 0
    output = capsys.readouterr().out
    assert "detection example" in output
    assert "no database write" in output


def test_example_persistence_requires_and_honors_explicit_opt_in(monkeypatch, capsys):
    writes = []
    monkeypatch.setattr(detection_cli, "detect", lambda frame, threshold: EXAMPLE_ROWS)
    monkeypatch.setattr(store, "write", lambda rows: writes.append(rows) or len(rows))

    assert detection_cli.main([]) == 0
    assert writes == []
    assert "no database write" in capsys.readouterr().out

    assert detection_cli.main(["--write-example"]) == 0
    assert writes == [EXAMPLE_ROWS]
    assert "by explicit request" in capsys.readouterr().out


def test_db_path_uses_idempotent_writer_and_replay_skips_existing_keys(monkeypatch, capsys):
    monkeypatch.setattr(detection_cli, "_fetch_from_db", lambda **kwargs: pd.DataFrame())
    monkeypatch.setattr(detection_cli, "detect", lambda frame, threshold: EXAMPLE_ROWS)
    inserted = set()
    sql_seen = []
    stored_batches = []

    class Cursor:
        rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def executemany(self, sql, values):
            sql_seen.append(sql)
            stored_batches.append(list(values))
            self.rowcount = 0
            for value in stored_batches[-1]:
                key = (value[0], value[1], value[2], value[3])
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

    monkeypatch.setattr(store, "_connect", lambda: Connection())

    assert detection_cli.main(["--from-db"]) == 0
    assert detection_cli.main(["--from-db"]) == 0
    assert len(inserted) == 2
    assert len(sql_seen) == 2
    assert all("ON CONFLICT (ts, module, service, kind) DO NOTHING" in sql for sql in sql_seen)
    normalized = [store.normalize([candidate])[0] for candidate in EXAMPLE_ROWS]
    assert stored_batches[0] == normalized
    assert [row[1:4] for row in stored_batches[0]] == [
        ("detect", "orders", "anomaly_score"),
        ("detect", "orders", "anomaly_flag"),
    ]
    assert [row[0] for row in stored_batches[0]] == [123.0, 123.0]
    assert [row[5] for row in stored_batches[0]] == [store.normalize([row])[0][5] for row in EXAMPLE_ROWS]
    assert "detected from DB" in capsys.readouterr().out
