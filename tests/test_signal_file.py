import json
from datetime import datetime, timezone

import pytest

from orchestrator.signal_file import SignalFileError, read_signal

NOW = datetime(2026, 12, 9, 13, 30, tzinfo=timezone.utc)


def doc(**overrides):
    d = {
        "schema_version": 1,
        "run_date": "2026-12-09",
        "generated_at": "2026-12-09T12:50:00Z",
        "valid_until": "2026-12-09T16:00:00Z",
        "generator": "test",
        "signals": [
            {"ticker": "AVGO", "action": "BUY", "rating": "Overweight", "confidence": 0.6,
             "reasoning": "추세 양호", "data_as_of": "2026-12-08"},
            {"ticker": "MSFT", "action": "SELL", "rating": "Underweight", "reasoning": "약세"},
        ],
    }
    d.update(overrides)
    return d


def write(tmp_path, content):
    path = tmp_path / "2026-12-09.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def read(tmp_path, ticker="AVGO"):
    return read_signal(ticker, "2026-12-09", signals_dir=str(tmp_path), now=NOW)


def test_valid_file_returns_same_tuple_as_run_analysis(tmp_path, capsys):
    write(tmp_path, doc())
    assert read(tmp_path) == ("BUY", "추세 양호", "Overweight")
    assert read(tmp_path, "MSFT") == ("SELL", "약세", "Underweight")
    assert "sha256=" in capsys.readouterr().out


def sig(**overrides):
    return [{"ticker": "AVGO", "action": "BUY", "rating": "Buy", **overrides}]


@pytest.mark.parametrize("content", [
    "{not json",
    "[]",
    doc(schema_version=2),
    doc(run_date="2026-12-08"),
    doc(valid_until="2026-12-09T13:00:00Z"),
    doc(generated_at="2026-12-09T01:00:00Z"),
    doc(valid_until="2026-12-09T16:00:00"),  # 시간대 없음
    doc(generated_at="어제"),
    doc(signals="AVGO BUY"),
    doc(signals=sig(action="STRONG_BUY")),
    doc(signals=sig(rating="Accumulate")),
    doc(signals=sig(action="SELL")),  # rating Buy 와 모순
    doc(signals=sig() + sig()),  # 중복
    doc(signals=[{"ticker": "MSFT", "action": "HOLD", "rating": "Hold"}]),  # watchlist 종목 없음
])
def test_bad_file_is_rejected(tmp_path, content):
    write(tmp_path, content)
    with pytest.raises(SignalFileError):
        read(tmp_path)


def test_missing_file_is_rejected(tmp_path):
    with pytest.raises(SignalFileError, match="없음"):
        read(tmp_path)
