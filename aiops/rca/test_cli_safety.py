from aiops.core import store
from aiops.rca import __main__ as rca_cli
from aiops.rca import culprit_rank


def test_rca_default_example_does_not_write(capsys, monkeypatch):
    monkeypatch.setattr(store, "write", lambda rows: (_ for _ in ()).throw(AssertionError("write called")))
    assert rca_cli.main([]) == 0
    output = capsys.readouterr().out
    assert "RCA dependency-graph example" in output
    assert "no database write" in output


def test_rca_ranking_example_does_not_write_without_opt_in(capsys, monkeypatch):
    monkeypatch.setattr(store, "write", lambda rows: (_ for _ in ()).throw(AssertionError("write called")))
    assert culprit_rank.main([]) == 0
    assert "RCA example (no database write)" in capsys.readouterr().out


def test_rca_example_write_requires_opt_in(capsys, monkeypatch):
    writes = []
    monkeypatch.setattr(store, "write", lambda rows: writes.append(rows) or len(rows))

    assert culprit_rank.main([]) == 0
    assert writes == []
    capsys.readouterr()

    assert rca_cli.main(["--write-example"]) == 0
    assert len(writes) == 1
    assert all(row["module"] == "rca" and row["kind"] == "culprit_rank" for row in writes[0])
    assert "by explicit request" in capsys.readouterr().out
