import json
from datetime import datetime, timezone

import pytest

from orchestrator.signal_file import (
    SignalFileError,
    held_symbols,
    load_day_signals,
    read_universe,
    recent_tickers,
    write_holdings,
)

NOW = datetime(2026, 12, 9, 13, 30, tzinfo=timezone.utc)
HELD = ["AVGO", "JPM"]
UNIVERSE = {"AVGO", "MSFT", "NVDA", "AMD", "TSLA"}


def sig(ticker, action="BUY", rating="Buy", **extra):
    return {"ticker": ticker, "action": action, "rating": rating, **extra}


def doc(**overrides):
    d = {
        "schema_version": 1,
        "run_date": "2026-12-09",
        "generated_at": "2026-12-09T12:50:00Z",
        "valid_until": "2026-12-09T16:00:00Z",
        "generator": "test",
        "signals": [
            sig("AVGO", "BUY", "Overweight", reasoning="추세 양호", confidence=0.6, data_as_of="2026-12-08"),
            sig("JPM", "SELL", "Underweight", reasoning="약세"),
            sig("MSFT", "HOLD", "Hold"),
        ],
    }
    d.update(overrides)
    return d


def write(tmp_path, content, name="2026-12-09.json"):
    (tmp_path / name).write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def load(tmp_path, held=HELD, max_rotating=3):
    return load_day_signals("2026-12-09", held, UNIVERSE, max_rotating, 5, signals_dir=str(tmp_path), now=NOW)


def test_valid_file_returns_held_first_then_rotating(tmp_path, capsys):
    write(tmp_path, doc())
    signals, warnings = load(tmp_path)
    assert list(signals) == ["AVGO", "JPM", "MSFT"]
    assert signals["AVGO"] == ("BUY", "추세 양호", "Overweight")
    assert signals["JPM"] == ("SELL", "약세", "Underweight")
    assert warnings == []
    assert "sha256=" in capsys.readouterr().out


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
    doc(signals=[sig(t) for t in ("MSFT", "NVDA", "AMD", "TSLA")]),  # 비보유 4 > 상한 3
])
def test_bad_file_is_rejected_whole(tmp_path, content):
    write(tmp_path, content)
    with pytest.raises(SignalFileError):
        load(tmp_path)


def test_missing_file_is_rejected(tmp_path):
    with pytest.raises(SignalFileError, match="없음"):
        load(tmp_path)


def test_rotating_cap_counts_only_non_held(tmp_path):
    write(tmp_path, doc(signals=[sig("AVGO"), sig("JPM", "HOLD", "Hold"), sig("MSFT")]))
    signals, _ = load(tmp_path, max_rotating=1)
    assert set(signals) == {"AVGO", "JPM", "MSFT"}


@pytest.mark.parametrize("bad, reason", [
    (sig("MSFT", "STRONG_BUY"), "enum"),
    (sig("MSFT", rating="Accumulate"), "enum"),
    (sig("MSFT", "SELL", "Buy"), "모순"),
    (sig("QQQM"), "universe"),
])
def test_bad_rotating_entry_is_dropped_with_warning(tmp_path, bad, reason):
    write(tmp_path, doc(signals=[sig("AVGO"), sig("JPM", "HOLD", "Hold"), bad]))
    signals, warnings = load(tmp_path)
    assert set(signals) == {"AVGO", "JPM"}
    assert any(reason in w for w in warnings)


def test_duplicate_entry_is_dropped(tmp_path):
    write(tmp_path, doc(signals=[sig("AVGO"), sig("JPM", "HOLD", "Hold"), sig("MSFT"), sig("MSFT", "SELL", "Sell")]))
    signals, warnings = load(tmp_path)
    assert "MSFT" not in signals
    assert any("모호" in w for w in warnings)


def test_held_outside_universe_is_allowed(tmp_path):
    write(tmp_path, doc())
    signals, warnings = load(tmp_path)
    assert "JPM" not in UNIVERSE and signals["JPM"][0] == "SELL"


def test_missing_or_invalid_held_becomes_hold_with_warning(tmp_path):
    write(tmp_path, doc(signals=[sig("AVGO", "BUY", "Sell")]))  # AVGO 모순, JPM 누락
    signals, warnings = load(tmp_path)
    assert signals["AVGO"][0] == "HOLD" and signals["JPM"][0] == "HOLD"
    assert any("JPM" in w and "HOLD" in w for w in warnings)
    assert any("AVGO" in w and "HOLD" in w for w in warnings)


def test_recently_analyzed_rotating_ticker_only_warns(tmp_path):
    write(tmp_path, doc(signals=[sig("MSFT")]), name="2026-12-06.json")
    write(tmp_path, doc(signals=[sig("NVDA")]), name="2026-12-01.json")  # 5일 밖
    write(tmp_path, "{broken", name="2026-12-08.json")
    write(tmp_path, doc(signals=[sig("AVGO"), sig("JPM", "HOLD", "Hold"), sig("MSFT"), sig("NVDA")]))
    signals, warnings = load(tmp_path)
    assert {"MSFT", "NVDA"} <= set(signals)
    rotation = [w for w in warnings if "회전" in w]
    assert len(rotation) == 1 and "MSFT" in rotation[0]
    assert recent_tickers("2026-12-09", 5, str(tmp_path)) == {"MSFT"}


def test_holdings_file_has_tickers_only(tmp_path):
    items = [
        {"symbol": "NVDA", "quantity": "3", "marketValue": {"amount": "500"}},
        {"symbol": "AAPL", "quantity": "0", "marketValue": {"amount": "0"}},
        {"symbol": "AVGO", "quantity": "1.5", "marketValue": {"amount": "400"}},
    ]
    path = write_holdings(held_symbols(items), path=str(tmp_path / "h" / "latest.json"), now=NOW)
    assert json.loads(open(path, encoding="utf-8").read()) == {
        "as_of": "2026-12-09T13:30:00+00:00", "tickers": ["AVGO", "NVDA"],
    }


def test_read_universe_skips_comments(tmp_path):
    (tmp_path / "u.txt").write_text("# head\nAAPL\n\nMSFT  # note\n", encoding="utf-8")
    assert read_universe(str(tmp_path / "u.txt")) == {"AAPL", "MSFT"}


def test_repo_universe_file_is_nasdaq100_plus_sp500():
    universe = read_universe("universe.txt")
    assert 500 <= len(universe) <= 560 and {"AAPL", "NVDA", "SHOP", "JPM", "LLY", "BRK-B"} <= universe


# --- 마감 전 세션 (<date>-close.json) ---
CLOSE_NOW = datetime(2026, 12, 9, 20, 30, tzinfo=timezone.utc)  # 15:30 EST


def close_doc(**overrides):
    return doc(**{"session": "close", "generated_at": "2026-12-09T19:00:00Z",
                  "valid_until": "2026-12-09T20:50:00Z", **overrides})


def load_close(tmp_path, now=CLOSE_NOW):
    return load_day_signals("2026-12-09", HELD, UNIVERSE, 3, 5, signals_dir=str(tmp_path), now=now,
                            session="close")


def test_close_session_reads_its_own_file(tmp_path):
    write(tmp_path, doc())  # 오전 파일만 있으면 마감 전 세션은 파일 없음
    with pytest.raises(SignalFileError, match="2026-12-09-close.json"):
        load_close(tmp_path)
    write(tmp_path, close_doc(signals=[sig("AVGO", "SELL", "Sell")]), name="2026-12-09-close.json")
    signals, _ = load_close(tmp_path)
    assert signals["AVGO"][0] == "SELL"
    assert load(tmp_path)[0]["AVGO"][0] == "BUY"  # 오전 세션은 그대로 기존 파일


@pytest.mark.parametrize("content, reason", [
    (close_doc(session="open"), "session"),
    (doc(generated_at="2026-12-09T19:00:00Z", valid_until="2026-12-09T20:50:00Z"), "session"),  # session 누락
    (close_doc(generated_at="2026-12-09T14:00:00Z"), "09:30 ET"),  # 09:00 EST, 장 시작 전 데이터
    (close_doc(generated_at="2026-12-09T17:00:00Z"), "오래됨"),  # 3시간 초과
    (close_doc(valid_until="2026-12-09T20:00:00Z"), "valid_until"),
])
def test_close_file_session_and_freshness_checks(tmp_path, content, reason):
    write(tmp_path, content, name="2026-12-09-close.json")
    with pytest.raises(SignalFileError, match=reason):
        load_close(tmp_path)


def test_open_file_with_close_session_tag_is_rejected(tmp_path):
    write(tmp_path, doc(session="close"))
    with pytest.raises(SignalFileError, match="session"):
        load(tmp_path)


def test_close_session_market_open_uses_edt_in_summer(tmp_path):
    # EDT 09:30 = 13:30Z. 13:40Z 생성은 장중이라 통과, 같은 시각이 EST 였다면 장 시작 전.
    write(tmp_path, close_doc(run_date="2026-07-09", generated_at="2026-07-09T13:40:00Z",
                              valid_until="2026-07-09T19:50:00Z"), name="2026-07-09-close.json")
    signals, _ = load_day_signals("2026-07-09", HELD, UNIVERSE, 3, signals_dir=str(tmp_path),
                                  now=datetime(2026, 7, 9, 15, 0, tzinfo=timezone.utc), session="close")
    assert "AVGO" in signals


def test_recent_tickers_includes_previous_close_files(tmp_path):
    write(tmp_path, doc(signals=[sig("AMD")]), name="2026-12-08-close.json")
    write(tmp_path, doc(signals=[sig("TSLA")]), name="2026-12-09-close.json")  # 당일은 제외
    assert recent_tickers("2026-12-09", 5, str(tmp_path)) == {"AMD"}
