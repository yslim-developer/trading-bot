import importlib.util

import pandas as pd

spec = importlib.util.spec_from_file_location("dump_market_data", "scripts/dump_market_data.py")
dump = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dump)


def test_intraday_uses_todays_partial_bar():
    idx = pd.to_datetime(["2026-12-09", "2026-12-10"]).tz_localize("America/New_York")
    close = pd.Series([100.0, 103.5], index=idx)
    volume = pd.Series([5_000_000, 1_234_567], index=idx)

    assert dump.intraday(close, volume, "2026-12-10") == {
        "price": 103.5, "prev_close": 100.0, "change_pct": 3.5, "volume": 1_234_567,
    }
    assert "error" in dump.intraday(close, volume, "2026-12-11")  # 당일 봉이 아직 없음
