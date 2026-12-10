from aiops.core import store
from aiops.detection import lstm_autoencoder


EXAMPLE_ROWS = [
    {"ts": 15.0, "module": "detect", "service": "orders",
     "kind": "anomaly_score_seq", "value": 0.1,
     "meta": {"detector": "lstm_autoencoder", "window": 2,
              "features": lstm_autoencoder.FEATURES}},
]


def test_lstm_example_does_not_write_by_default(monkeypatch, capsys):
    monkeypatch.setattr(lstm_autoencoder, "score_frame", lambda frame: EXAMPLE_ROWS)
    monkeypatch.setattr(store, "write", lambda rows: (_ for _ in ()).throw(AssertionError("write called")))

    assert lstm_autoencoder.main([]) == 0
    output = capsys.readouterr().out
    assert "LSTM example" in output
    assert "no database write" in output


def test_lstm_example_write_requires_opt_in(monkeypatch, capsys):
    writes = []
    monkeypatch.setattr(lstm_autoencoder, "score_frame", lambda frame: EXAMPLE_ROWS)
    monkeypatch.setattr(store, "write", lambda rows: writes.append(rows) or len(rows))

    assert lstm_autoencoder.main([]) == 0
    assert writes == []
    capsys.readouterr()

    assert lstm_autoencoder.main(["--write-example"]) == 0
    assert writes == [EXAMPLE_ROWS]
    assert "by explicit request" in capsys.readouterr().out
