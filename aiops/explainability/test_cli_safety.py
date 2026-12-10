from aiops.core import store
from aiops.explainability import attribution


def test_explainability_example_does_not_write_by_default(capsys, monkeypatch):
    monkeypatch.setattr(store, "write", lambda rows: (_ for _ in ()).throw(AssertionError("write called")))
    monkeypatch.setattr(store, "write_idempotent", lambda rows: (_ for _ in ()).throw(AssertionError("idempotent write called")))

    assert attribution.main([]) == 0
    output = capsys.readouterr().out
    assert "explainability example (no database write)" in output
    assert '"kind": "attribution"' in output


def test_explainability_example_write_requires_opt_in(monkeypatch, capsys):
    writes = []
    monkeypatch.setattr(store, "write", lambda rows: writes.append(rows) or len(rows))

    assert attribution.main([]) == 0
    assert writes == []
    capsys.readouterr()

    assert attribution.main(["--write-example"]) == 0
    assert len(writes) == 1
    assert writes[0][0]["module"] == "explain"
    assert "by explicit request" in capsys.readouterr().out
