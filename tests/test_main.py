import os
import sqlite3
from types import SimpleNamespace

import pytest

import orchestrator.main as main_module

REAL_WAIT_UNTIL_TRADE_TIME = main_module._wait_until_trade_time
import orchestrator.state as state_module
from orchestrator.config import RegimeSwitchConfig
from orchestrator.risk_engine import AccountState, RiskLimits
from orchestrator.state import init_db, mark_order_placed, mark_run_started, record_order
from orchestrator.toss_client import TossApiError
from orchestrator.trading_agents_client import FallbackExhaustedError, QuotaExhaustedError


def make_config():
    return SimpleNamespace(
        watchlist=["AAPL", "MSFT"],
        risk_limits=RiskLimits(
            buy_cash_ratio=0.95,
            max_position_pct=100.0,
            daily_loss_circuit_pct=-3.0,
            max_concurrent_positions=5,
        ),
        run_time_kst="22:40",
        toss_client_id="id",
        toss_client_secret="secret",
        telegram_bot_token="tok",
        telegram_chat_id="chat",
        healthcheck_ping_url="https://hc-ping.com/test123",
        approval_enabled=False,
        approval_timeout_minutes=20,
        regime_switch=RegimeSwitchConfig(enabled=False),
        analysis_source="api",
    )


class FakeTossClient:
    def __init__(self, *args, **kwargs):
        self.orders = []

    def is_us_market_open_today(self):
        return True

    def get_account_state(self, watchlist):
        return AccountState(positions_usd={}, daily_pnl_pct=0.0)

    def place_market_buy(self, ticker, amount_usd, client_order_id):
        self.orders.append(("BUY", ticker, amount_usd))
        return {"orderId": "1", "clientOrderId": client_order_id}

    def get_holding_quantity(self, ticker):
        return "0"

    def get_holdings(self):
        return [
            {"symbol": "NVTS", "quantity": "20", "averagePurchasePrice": "11.8",
             "marketValue": {"amount": "157.6"}},
        ]

    def get_purchasing_power_usd(self):
        return 1000.0

    def place_market_sell(self, ticker, quantity, client_order_id):
        self.orders.append(("SELL", ticker, quantity))
        return {"orderId": "1", "clientOrderId": client_order_id}


@pytest.fixture(autouse=True)
def patch_dependencies(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "load_config", lambda: make_config())
    monkeypatch.setattr(main_module, "TossClient", FakeTossClient)
    monkeypatch.setattr(main_module, "run_analysis", lambda ticker, run_date: ("BUY", "", "Buy"))
    monkeypatch.setattr(main_module, "send_telegram_message", lambda config, text: None)
    monkeypatch.setattr(main_module, "ping_healthcheck", lambda config, suffix="": None)
    monkeypatch.setattr(
        main_module,
        "wait_for_telegram_reply",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("승인 모드가 꺼져 있으면 호출되면 안 됨")
        ),
    )
    monkeypatch.setattr(main_module, "DB_PATH", str(tmp_path / "trading.db"))
    monkeypatch.setattr(main_module, "SELL_SETTLE_SECONDS", 0)
    monkeypatch.setattr(main_module, "_wait_until_trade_time", lambda config: None)
    monkeypatch.setattr(main_module, "STOP_FILE", str(tmp_path / "STOP"))
    monkeypatch.chdir(tmp_path)


def test_stop_file_skips_everything(monkeypatch, tmp_path):
    (tmp_path / "STOP").write_text("stop")

    main_module.run(dry_run=False)

    conn = init_db(str(tmp_path / "trading.db"))
    row = conn.execute(
        "SELECT 1 FROM runs WHERE run_date = ?", (main_module.date.today().isoformat(),)
    ).fetchone()
    assert row is None


def test_normal_run_places_approved_orders(monkeypatch):
    captured_orders = {}

    class TrackingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            captured_orders.setdefault("buys", []).append((ticker, amount_usd))
            return super().place_market_buy(ticker, amount_usd, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", TrackingTossClient)

    main_module.run(dry_run=False)

    # USD 현금 1000 x 95% = 950 을 두 종목(둘 다 "Buy", 가중 2)에 반씩
    assert captured_orders["buys"] == [("AAPL", 475.0), ("MSFT", 475.0)]


def test_telegram_summary_includes_ai_reasoning(monkeypatch):
    monkeypatch.setattr(
        main_module,
        "run_analysis",
        lambda ticker, run_date: ("BUY", f"{ticker} 실적 모멘텀 강함", "Buy"),
    )

    sent = []
    monkeypatch.setattr(
        main_module, "send_telegram_message", lambda config, text: sent.append(text)
    )

    main_module.run(dry_run=False)

    summary = "\n".join(sent)
    assert "AAPL 실적 모멘텀 강함" in summary
    assert "MSFT 실적 모멘텀 강함" in summary


def test_dry_run_does_not_place_orders(monkeypatch):
    orders_placed = []

    class TrackingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            orders_placed.append(ticker)
            return super().place_market_buy(ticker, amount_usd, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", TrackingTossClient)

    main_module.run(dry_run=True)

    assert orders_placed == []


def test_circuit_breaker_blocks_only_the_losing_ticker(monkeypatch):
    class LosingTossClient(FakeTossClient):
        def get_account_state(self, watchlist):
            return AccountState(
                positions_usd={"AAPL": 50.0}, daily_pnl_pct=-5.0,
                daily_pnl_pct_by_ticker={"AAPL": -4.0},
            )

        def get_holdings(self):
            return [{"symbol": "AAPL", "quantity": "1", "averagePurchasePrice": "50",
                     "marketValue": {"amount": "50"}, "dailyProfitLoss": {"rate": "-0.04"}}]

    tracking = LosingTossClient()
    monkeypatch.setattr(main_module, "TossClient", lambda *a, **k: tracking)

    main_module.run(dry_run=False)

    # 계좌 전체 -5% 여도 실행은 계속되고, -4% 인 AAPL 만 매수가 막힌다
    assert [o[1] for o in tracking.orders] == ["MSFT"]


def test_us_market_holiday_skips_analysis_and_marks_completed(monkeypatch):
    class ClosedMarketTossClient(FakeTossClient):
        def is_us_market_open_today(self):
            return False

    monkeypatch.setattr(main_module, "TossClient", ClosedMarketTossClient)
    monkeypatch.setattr(
        main_module,
        "run_analysis",
        lambda ticker, run_date: (_ for _ in ()).throw(AssertionError("should not analyze")),
    )

    sent = []
    monkeypatch.setattr(
        main_module, "send_telegram_message", lambda config, text: sent.append(text)
    )

    main_module.run(dry_run=False)

    assert any("휴장일" in text for text in sent)

    conn = init_db(main_module.DB_PATH)
    run_date = main_module.date.today().isoformat()
    row = conn.execute(
        "SELECT status FROM runs WHERE run_date = ?", (run_date,)
    ).fetchone()
    assert row[0] == "completed"


def test_already_placed_order_is_skipped_on_retry(monkeypatch):
    # 크래시 후 재실행 시나리오: AAPL은 이전 실행에서 이미 주문이 체결됨
    run_date = main_module.date.today().isoformat()
    conn = init_db(main_module.DB_PATH)
    mark_run_started(conn, run_date)
    record_order(conn, run_date, "AAPL", "BUY", 100.0, True, "approved")
    mark_order_placed(conn, run_date, "AAPL", "BUY", "order-1")
    conn.close()

    captured = {"buys": []}

    class TrackingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            captured["buys"].append(ticker)
            return super().place_market_buy(ticker, amount_usd, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", TrackingTossClient)

    main_module.run(dry_run=False)

    assert captured["buys"] == ["MSFT"]


def test_healthcheck_pings_start_and_success_on_normal_run(monkeypatch):
    pings = []
    monkeypatch.setattr(
        main_module, "ping_healthcheck", lambda config, suffix="": pings.append(suffix)
    )

    main_module.run(dry_run=False)

    assert pings == ["/start", ""]


def test_healthcheck_pings_success_only_on_stop_file_without_start(monkeypatch, tmp_path):
    pings = []
    monkeypatch.setattr(
        main_module, "ping_healthcheck", lambda config, suffix="": pings.append(suffix)
    )
    (tmp_path / "STOP").write_text("stop")

    main_module.run(dry_run=False)

    assert pings == [""]


def test_healthcheck_pings_fail_on_unhandled_exception(monkeypatch):
    pings = []
    monkeypatch.setattr(
        main_module, "ping_healthcheck", lambda config, suffix="": pings.append(suffix)
    )
    monkeypatch.setattr(
        main_module,
        "run_analysis",
        lambda ticker, run_date: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    class BrokenTossClient(FakeTossClient):
        def get_account_state(self, watchlist):
            raise RuntimeError("account fetch broke")

    monkeypatch.setattr(main_module, "TossClient", BrokenTossClient)

    with pytest.raises(RuntimeError):
        main_module.run(dry_run=False)

    assert pings == ["/start", "/fail"]


def test_quota_exhausted_error_produces_distinct_message_and_continues(monkeypatch):
    def fake_run_analysis(ticker, run_date):
        if ticker == "AAPL":
            raise QuotaExhaustedError(f"{ticker}: Gemini 일일 요청 한도 초과")
        return "BUY", "", "Buy"

    monkeypatch.setattr(main_module, "run_analysis", fake_run_analysis)

    sent = []
    monkeypatch.setattr(
        main_module, "send_telegram_message", lambda config, text: sent.append(text)
    )

    captured_orders = {}

    class TrackingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            captured_orders.setdefault("buys", []).append(ticker)
            return super().place_market_buy(ticker, amount_usd, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", TrackingTossClient)

    main_module.run(dry_run=False)

    assert any(
        "Gemini 일일 요청 한도 초과" in text and "AAPL" in text for text in sent
    )
    # 한도 초과 종목만 스킵하고 나머지는 계속 진행 (전체 중단 아님)
    assert captured_orders["buys"] == ["MSFT"]


def test_fallback_exhausted_error_produces_distinct_message_and_continues(monkeypatch):
    def fake_run_analysis(ticker, run_date):
        if ticker == "AAPL":
            raise FallbackExhaustedError(f"{ticker}: Gemini 한도 초과 + groq 폴백도 실패")
        return "BUY", "", "Buy"

    monkeypatch.setattr(main_module, "run_analysis", fake_run_analysis)

    sent = []
    monkeypatch.setattr(
        main_module, "send_telegram_message", lambda config, text: sent.append(text)
    )

    captured_orders = {}

    class TrackingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            captured_orders.setdefault("buys", []).append(ticker)
            return super().place_market_buy(ticker, amount_usd, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", TrackingTossClient)

    main_module.run(dry_run=False)

    # "내일 리셋되면 괜찮다"는 QuotaExhaustedError 문구가 아니라, 폴백 자체가
    # 죽어서 리셋과 무관하게 재발 가능하다는 걸 명확히 알리는 전용 메시지여야
    # 한다 (일반 Exception 핸들러가 str(exc)만 그대로 echo 하는 것과 구분).
    assert any(
        "groq 폴백" in text and "AAPL 분석 실패" in text
        for text in sent
    )
    assert not any("내일 자동 리셋됨" in text for text in sent)
    # 실패 종목만 스킵하고 나머지는 계속 진행 (전체 중단 아님)
    assert captured_orders["buys"] == ["MSFT"]


def make_approval_config(**overrides):
    config = make_config()
    config.approval_enabled = True
    config.approval_timeout_minutes = 20
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def test_approval_mode_places_orders_when_approved(monkeypatch):
    monkeypatch.setattr(main_module, "load_config", lambda: make_approval_config())
    monkeypatch.setattr(main_module, "wait_for_telegram_reply", lambda config, timeout_seconds: "approved")

    captured_orders = {}

    class TrackingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            captured_orders.setdefault("buys", []).append(ticker)
            return super().place_market_buy(ticker, amount_usd, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", TrackingTossClient)

    main_module.run(dry_run=False)

    assert captured_orders["buys"] == ["AAPL", "MSFT"]


def test_approval_mode_skips_orders_when_rejected(monkeypatch):
    monkeypatch.setattr(main_module, "load_config", lambda: make_approval_config())
    monkeypatch.setattr(main_module, "wait_for_telegram_reply", lambda config, timeout_seconds: "rejected")

    orders_placed = []

    class TrackingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            orders_placed.append(ticker)
            return super().place_market_buy(ticker, amount_usd, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", TrackingTossClient)

    main_module.run(dry_run=False)

    assert orders_placed == []

    # 판단 근거는 여전히 기록되어야 함 (승인 대기와 무관하게)
    conn = init_db(main_module.DB_PATH)
    run_date = main_module.date.today().isoformat()
    rows = conn.execute(
        "SELECT ticker, approved, placed FROM orders WHERE run_date = ?", (run_date,)
    ).fetchall()
    assert len(rows) == 2
    assert all(approved == 1 and placed == 0 for _, approved, placed in rows)

    # 거부됐으면 당일 재시도가 가능해야 함 (완료 처리되면 안 됨)
    run_row = conn.execute(
        "SELECT status FROM runs WHERE run_date = ?", (run_date,)
    ).fetchone()
    assert run_row[0] != "completed"


def test_approval_mode_skips_orders_on_timeout(monkeypatch):
    monkeypatch.setattr(main_module, "load_config", lambda: make_approval_config())
    monkeypatch.setattr(main_module, "wait_for_telegram_reply", lambda config, timeout_seconds: "timeout")

    orders_placed = []

    class TrackingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            orders_placed.append(ticker)
            return super().place_market_buy(ticker, amount_usd, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", TrackingTossClient)

    main_module.run(dry_run=False)

    assert orders_placed == []

    conn = init_db(main_module.DB_PATH)
    run_date = main_module.date.today().isoformat()
    run_row = conn.execute(
        "SELECT status FROM runs WHERE run_date = ?", (run_date,)
    ).fetchone()
    assert run_row[0] != "completed"


def test_approval_mode_rejection_allows_same_day_retry(monkeypatch):
    # 첫 실행: 거부됨. 두번째 실행(같은 날, 재승인): 승인되면 실제로 주문이 나가야 함.
    replies = iter(["rejected", "approved"])
    monkeypatch.setattr(main_module, "load_config", lambda: make_approval_config())
    monkeypatch.setattr(
        main_module, "wait_for_telegram_reply", lambda config, timeout_seconds: next(replies)
    )

    orders_placed = []

    class TrackingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            orders_placed.append(ticker)
            return super().place_market_buy(ticker, amount_usd, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", TrackingTossClient)

    main_module.run(dry_run=False)  # 1차: 거부
    assert orders_placed == []

    main_module.run(dry_run=False)  # 2차: 같은 날 재시도, 승인
    assert orders_placed == ["AAPL", "MSFT"]


def test_approval_mode_not_invoked_when_nothing_approved(monkeypatch):
    config = make_approval_config()
    monkeypatch.setattr(main_module, "load_config", lambda: config)
    monkeypatch.setattr(main_module, "run_analysis", lambda ticker, run_date: ("HOLD", "", "Hold"))
    # wait_for_telegram_reply left unpatched-by-default (raises via autouse fixture if called)

    main_module.run(dry_run=False)  # 예외 없이 완료되어야 함 (승인 대기 안 탐)


def test_approval_mode_not_invoked_during_dry_run(monkeypatch):
    monkeypatch.setattr(main_module, "load_config", lambda: make_approval_config())
    # wait_for_telegram_reply left unpatched-by-default (raises via autouse fixture if called)

    main_module.run(dry_run=True)  # 예외 없이 완료되어야 함 (드라이런은 승인 대기 안 탐)


def test_toss_api_error_on_placement_does_not_abort_remaining_orders(monkeypatch):
    attempted = []

    class FailingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            attempted.append(ticker)
            raise TossApiError(401, "unauthorized", "token expired")

    monkeypatch.setattr(main_module, "TossClient", FailingTossClient)

    sent = []
    monkeypatch.setattr(
        main_module, "send_telegram_message", lambda config, text: sent.append(text)
    )

    main_module.run(dry_run=False)  # 예외 없이 완료되어야 함

    # watchlist == ["AAPL", "MSFT"]; a failure on the first ticker must not
    # stop the second ticker's order from being attempted
    assert attempted == ["AAPL", "MSFT"]
    assert any("주문 실패" in text and "토스 API 오류" in text for text in sent)

    conn = init_db(main_module.DB_PATH)
    run_date = main_module.date.today().isoformat()
    # run must still be marked completed so it isn't blindly retried same-day
    row = conn.execute(
        "SELECT status FROM runs WHERE run_date = ?", (run_date,)
    ).fetchone()
    assert row[0] == "completed"


def test_mark_order_placed_retries_and_succeeds_without_failure_message(monkeypatch):
    call_count = {"n": 0}

    def flaky_mark_order_placed(conn, run_date, ticker, action, order_id, quantity=None):
        call_count["n"] += 1
        if call_count["n"] < 2:
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(state_module, "mark_order_placed", flaky_mark_order_placed)

    sent = []
    monkeypatch.setattr(
        main_module, "send_telegram_message", lambda config, text: sent.append(text)
    )

    main_module.run(dry_run=False)

    summary = "\n".join(sent)
    assert "로컬 기록 실패" not in summary
    # AAPL: 1번째 실패 + 재시도 성공 (2회), MSFT: 첫 시도 성공 (1회) = 총 3회
    assert call_count["n"] == 3


def test_mark_order_placed_failure_is_reported_distinctly(monkeypatch):
    def raising_mark_order_placed(conn, run_date, ticker, action, order_id, quantity=None):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(state_module, "mark_order_placed", raising_mark_order_placed)

    sent = []
    monkeypatch.setattr(
        main_module, "send_telegram_message", lambda config, text: sent.append(text)
    )

    main_module.run(dry_run=False)

    summary = "\n".join(sent)
    assert "체결됐으나 로컬 기록 실패" in summary
    assert "order_id=1" in summary
    assert "수동 확인 필요" in summary
    # must be distinguishable from a normal placement failure line
    assert "주문 실패" not in summary.split("체결됐으나")[0].split("\n")[-1]


def test_sell_flow_places_order_with_holding_quantity(monkeypatch):
    calls = {"get_holding_quantity": [], "place_market_sell": []}

    class SellTossClient(FakeTossClient):
        def get_account_state(self, watchlist):
            return AccountState(positions_usd={"AAPL": 500.0}, daily_pnl_pct=0.0)

        def get_holding_quantity(self, ticker):
            calls["get_holding_quantity"].append(ticker)
            return "3.5"

        def place_market_sell(self, ticker, quantity, client_order_id):
            calls["place_market_sell"].append((ticker, quantity, client_order_id))
            return {"orderId": "sell-1", "clientOrderId": client_order_id}

    monkeypatch.setattr(main_module, "TossClient", SellTossClient)
    monkeypatch.setattr(
        main_module,
        "run_analysis",
        lambda ticker, run_date: ("SELL", "", "Sell") if ticker == "AAPL" else ("HOLD", ""),
    )

    main_module.run(dry_run=False)

    run_date = main_module.date.today().isoformat()
    assert calls["get_holding_quantity"] == ["AAPL"]
    assert calls["place_market_sell"] == [
        ("AAPL", "3.5", f"{run_date}-AAPL-SELL")
    ]

    conn = init_db(main_module.DB_PATH)
    row = conn.execute(
        "SELECT order_id, placed, quantity FROM orders WHERE run_date = ? AND ticker = ? AND action = 'SELL'",
        (run_date, "AAPL"),
    ).fetchone()
    assert row == ("sell-1", 1, "3.5")


def test_regime_disabled_does_not_call_regime_module(monkeypatch, tmp_path):
    called = {"fetch": False}

    def fake_fetch(*a, **k):
        called["fetch"] = True
        return None

    monkeypatch.setattr("orchestrator.regime.fetch_regime_data", fake_fetch)
    main_module.run(dry_run=True)
    assert called["fetch"] is False


def test_regime_data_failure_keeps_long_flow(monkeypatch, tmp_path):
    cfg = make_config()
    cfg.regime_switch.enabled = True
    monkeypatch.setattr(main_module, "load_config", lambda: cfg)
    monkeypatch.setattr("orchestrator.regime.fetch_regime_data", lambda *a, **k: None)

    ran = []
    monkeypatch.setattr(
        main_module, "run_analysis",
        lambda ticker, run_date: ran.append(ticker) or ("HOLD", ""),
    )
    main_module.run(dry_run=False)
    assert ran == ["AAPL", "MSFT"]  # 데이터 실패해도 롱 흐름 정상 진행


def test_regime_risk_off_transition_genuinely_skips_long_analysis(monkeypatch, tmp_path):
    cfg = make_config()
    cfg.regime_switch.enabled = True
    monkeypatch.setattr(main_module, "load_config", lambda: cfg)

    from orchestrator.regime import RegimeData
    monkeypatch.setattr(
        "orchestrator.regime.fetch_regime_data",
        lambda *a, **k: RegimeData(qqq_close=90.0, sma200=100.0, sma50=95.0, vix=30.0),
    )
    analysis_calls = []
    monkeypatch.setattr(
        main_module, "run_analysis",
        lambda ticker, run_date: analysis_calls.append(ticker) or ("BUY", ""),
    )

    from datetime import date, timedelta
    from orchestrator import state as state_module
    seed = init_db(str(tmp_path / "trading.db"))
    yday = (date.today() - timedelta(days=1)).isoformat()
    state_module.record_regime_signal(seed, yday, 1, 0, 90.0, 100.0, 95.0, 30.0)
    seed.close()

    main_module.run(dry_run=False)

    assert analysis_calls == []
    check = init_db(str(tmp_path / "trading.db"))
    assert check.execute("SELECT regime FROM regime_state WHERE id=1").fetchone()[0] == "risk_off"
    check.close()


def test_regime_switch_back_to_risk_on_resumes_long_flow(monkeypatch, tmp_path):
    cfg = make_config()
    cfg.regime_switch.enabled = True
    monkeypatch.setattr(main_module, "load_config", lambda: cfg)

    from orchestrator.regime import RegimeData
    monkeypatch.setattr(
        "orchestrator.regime.fetch_regime_data",
        lambda *a, **k: RegimeData(qqq_close=110.0, sma200=100.0, sma50=105.0, vix=15.0),
    )
    analysis_calls = []
    monkeypatch.setattr(
        main_module, "run_analysis",
        lambda ticker, run_date: analysis_calls.append(ticker) or ("HOLD", ""),
    )

    inv = cfg.regime_switch.inverse_ticker
    sell_orders = []

    class InverseHeldTossClient(FakeTossClient):
        def get_holding_quantity(self, ticker):
            return "10" if ticker == inv else "0"

        def place_market_sell(self, ticker, quantity, client_order_id):
            sell_orders.append((ticker, quantity))
            return super().place_market_sell(ticker, quantity, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", InverseHeldTossClient)

    from datetime import date, timedelta
    from orchestrator import state as state_module
    seed = init_db(str(tmp_path / "trading.db"))
    state_module.set_regime(seed, "risk_off", (date.today() - timedelta(days=2)).isoformat())
    yday = (date.today() - timedelta(days=1)).isoformat()
    state_module.record_regime_signal(seed, yday, 0, 1, 110.0, 100.0, 105.0, 15.0)
    seed.close()

    main_module.run(dry_run=False)

    assert (inv, "10") in sell_orders          # inverse ETF sold off
    assert analysis_calls == ["AAPL", "MSFT"]  # long flow resumed
    check = init_db(str(tmp_path / "trading.db"))
    assert check.execute("SELECT regime FROM regime_state WHERE id=1").fetchone()[0] == "risk_on"
    check.close()


def test_regime_switch_executes_on_circuit_breaker_day(monkeypatch, tmp_path):
    cfg = make_config()
    cfg.regime_switch.enabled = True
    monkeypatch.setattr(main_module, "load_config", lambda: cfg)

    from orchestrator.regime import RegimeData
    monkeypatch.setattr(
        "orchestrator.regime.fetch_regime_data",
        lambda *a, **k: RegimeData(qqq_close=90.0, sma200=100.0, sma50=95.0, vix=30.0),
    )
    analysis_calls = []
    monkeypatch.setattr(
        main_module, "run_analysis",
        lambda ticker, run_date: analysis_calls.append(ticker) or ("BUY", ""),
    )

    sells = []

    class CircuitBreakerTossClient(FakeTossClient):
        def get_account_state(self, watchlist):
            return AccountState(positions_usd={"MSFT": 50.0}, daily_pnl_pct=-5.0)

        def get_holding_quantity(self, ticker):
            return "5" if ticker == "MSFT" else "0"

        def place_market_sell(self, ticker, quantity, client_order_id):
            sells.append(ticker)
            return super().place_market_sell(ticker, quantity, client_order_id)

    monkeypatch.setattr(main_module, "TossClient", CircuitBreakerTossClient)

    from datetime import date, timedelta
    from orchestrator import state as state_module
    seed = init_db(str(tmp_path / "trading.db"))
    yday = (date.today() - timedelta(days=1)).isoformat()
    state_module.record_regime_signal(seed, yday, 1, 0, 90.0, 100.0, 95.0, 30.0)
    seed.close()

    main_module.run(dry_run=False)

    assert analysis_calls == []          # long flow skipped by the switch
    assert "MSFT" in sells               # switch ran BEFORE the circuit-breaker early-return
    check = init_db(str(tmp_path / "trading.db"))
    assert check.execute("SELECT regime FROM regime_state WHERE id=1").fetchone()[0] == "risk_off"
    check.close()


def test_regime_data_failure_stays_defensive_when_risk_off(monkeypatch, tmp_path):
    cfg = make_config()
    cfg.regime_switch.enabled = True
    monkeypatch.setattr(main_module, "load_config", lambda: cfg)
    monkeypatch.setattr("orchestrator.regime.fetch_regime_data", lambda *a, **k: None)

    analysis_calls = []
    monkeypatch.setattr(
        main_module, "run_analysis",
        lambda ticker, run_date: analysis_calls.append(ticker) or ("BUY", ""),
    )

    from datetime import date, timedelta
    from orchestrator import state as state_module
    from orchestrator.state import has_run_completed_today
    seed = init_db(str(tmp_path / "trading.db"))
    state_module.set_regime(seed, "risk_off", (date.today() - timedelta(days=1)).isoformat())
    seed.close()

    main_module.run(dry_run=False)

    run_date = main_module.date.today().isoformat()
    assert analysis_calls == []          # no long buys resumed on a data-failure day
    check = init_db(str(tmp_path / "trading.db"))
    assert check.execute("SELECT regime FROM regime_state WHERE id=1").fetchone()[0] == "risk_off"
    assert has_run_completed_today(check, run_date)  # completed via the regime path
    check.close()


def test_run_records_full_holdings_snapshot():
    main_module.run(dry_run=False)

    conn = sqlite3.connect(main_module.DB_PATH)
    assert conn.execute("SELECT symbol, quantity FROM holdings").fetchall() == [("NVTS", "20")]


def test_sells_run_before_buys_and_buys_use_cash_read_after_sells(monkeypatch):
    calls = []

    class OrderedTossClient(FakeTossClient):
        def get_holding_quantity(self, ticker):
            return "3"

        def place_market_sell(self, ticker, quantity, client_order_id):
            calls.append(("SELL", ticker))
            return {"orderId": "s", "clientOrderId": client_order_id}

        def get_purchasing_power_usd(self):
            calls.append(("CASH",))
            return 200.0

        def place_market_buy(self, ticker, amount_usd, client_order_id):
            calls.append(("BUY", ticker, amount_usd))
            return {"orderId": "b", "clientOrderId": client_order_id}

    monkeypatch.setattr(main_module, "TossClient", OrderedTossClient)
    # watchlist 순서는 AAPL(BUY) -> MSFT(SELL) 이지만 매도가 먼저 나가야 한다
    monkeypatch.setattr(
        main_module, "run_analysis",
        lambda t, d: ("BUY", "", "Overweight") if t == "AAPL" else ("SELL", "", "Sell"),
    )

    main_module.run(dry_run=False)

    assert calls == [("SELL", "MSFT"), ("CASH",), ("BUY", "AAPL", 190.0)]


def test_wait_until_trade_time_sleeps_until_target_only_if_in_future(monkeypatch):
    monkeypatch.setattr(main_module, "_wait_until_trade_time", REAL_WAIT_UNTIL_TRADE_TIME)
    from datetime import datetime as real_datetime
    from zoneinfo import ZoneInfo

    slept = []
    monkeypatch.setattr(main_module.time, "sleep", lambda s: slept.append(s))
    config = "09:31"

    def at(h, m):
        class FakeDatetime:
            @staticmethod
            def now(tz):
                return real_datetime(2026, 11, 27, h, m, tzinfo=ZoneInfo("America/New_York"))
        return FakeDatetime

    monkeypatch.setattr(main_module, "datetime", at(7, 31))
    main_module._wait_until_trade_time(config)
    monkeypatch.setattr(main_module, "datetime", at(9, 40))  # 이미 지남 -> 바로 진행
    main_module._wait_until_trade_time(config)

    assert slept == [2 * 3600]


def _file_mode(monkeypatch, tmp_path, signals):
    import json
    from datetime import datetime, timedelta, timezone

    cfg = make_config()
    cfg.analysis_source = "file"
    cfg.universe_file = str(tmp_path / "universe.txt")
    cfg.rotating_slots = None  # -> max(3, 2 - 1) = 3
    cfg.recent_days = 5
    (tmp_path / "universe.txt").write_text("AAPL\nMSFT\nAMD\nTSLA\n", encoding="utf-8")
    monkeypatch.setattr(main_module, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_module, "run_analysis",
        lambda *a: (_ for _ in ()).throw(AssertionError("file 모드에서 API 호출 금지")),
    )
    toss = FakeTossClient()  # 보유: NVTS
    monkeypatch.setattr(main_module, "TossClient", lambda *a, **k: toss)
    messages = []
    monkeypatch.setattr(main_module, "send_telegram_message", lambda config, text: messages.append(text))

    now = datetime.now(timezone.utc)
    run_date = main_module.date.today().isoformat()
    (tmp_path / "data" / "signals").mkdir(parents=True)
    (tmp_path / "data" / "signals" / f"{run_date}.json").write_text(json.dumps({
        "schema_version": 1, "run_date": run_date,
        "generated_at": now.isoformat(), "valid_until": (now + timedelta(hours=1)).isoformat(),
        "signals": signals,
    }), encoding="utf-8")

    main_module.run(dry_run=False)
    return toss, messages


def test_file_mode_analyzes_held_plus_rotating_and_writes_holdings(monkeypatch, tmp_path):
    import json

    toss, messages = _file_mode(monkeypatch, tmp_path, [
        {"ticker": "AAPL", "action": "BUY", "rating": "Buy", "reasoning": "r"},
        {"ticker": "ZZZZ", "action": "BUY", "rating": "Buy"},  # universe 밖
    ])

    assert toss.orders == [("BUY", "AAPL", 950.0)]
    warning = next(m for m in messages if "신호 파일 경고" in m)
    assert "ZZZZ" in warning and "NVTS" in warning and "HOLD" in warning
    assert any("NVTS HOLD" in m for m in messages)  # 보유 종목은 HOLD 로 요약에 남는다
    holdings = json.loads((tmp_path / "data" / "holdings" / "latest.json").read_text(encoding="utf-8"))
    assert holdings["tickers"] == ["NVTS"] and "as_of" in holdings


def test_file_mode_rejects_whole_file_over_rotating_cap(monkeypatch, tmp_path):
    toss, messages = _file_mode(monkeypatch, tmp_path, [
        {"ticker": t, "action": "BUY", "rating": "Buy"} for t in ("AAPL", "MSFT", "AMD", "TSLA")
    ])

    assert toss.orders == []
    assert any("신호 파일 거부" in m and "상한 3" in m for m in messages)


# --- 마감 전 세션 (--session close) ---
def _close_mode(monkeypatch, tmp_path, signals, clock_et=(14, 45), window=True, after_wait=None, **cfg_over):
    """KST 로는 다음날 새벽(2026-12-11 04:45), ET 로는 2026-12-10 14:45 EST 에 close 세션을 돌린다."""
    import json
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    import orchestrator.signal_file as signal_file_module

    et = ZoneInfo("America/New_York")
    clock = [datetime(2026, 12, 10, *clock_et, tzinfo=et)]

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(main_module, "datetime", FakeDT)
    monkeypatch.setattr(signal_file_module, "datetime", FakeDT)
    if after_wait:
        monkeypatch.setattr(main_module, "_wait_until_trade_time",
                            lambda t: clock.__setitem__(0, clock[0].replace(hour=after_wait[0], minute=after_wait[1])))

    cfg = make_config()
    cfg.analysis_source = "file"
    cfg.universe_file = str(tmp_path / "universe.txt")
    cfg.rotating_slots = 3
    cfg.recent_days = 5
    cfg.close_trade_time_et = "14:45"
    cfg.close_cutoff_et = "14:55"
    cfg.close_block_open_traded = True
    for k, v in cfg_over.items():
        setattr(cfg, k, v)
    (tmp_path / "universe.txt").write_text("AAPL\nMSFT\nAMD\n", encoding="utf-8")
    monkeypatch.setattr(main_module, "load_config", lambda: cfg)

    class CloseToss(FakeTossClient):
        client_order_ids = []

        def us_regular_market_window(self):
            day = datetime(2026, 12, 10, tzinfo=et)
            return (day.replace(hour=9, minute=30), day.replace(hour=16)) if window else None

        def get_holding_quantity(self, ticker):
            return "20" if ticker == "NVTS" else "0"

        def place_market_buy(self, ticker, amount_usd, client_order_id):
            self.client_order_ids.append(client_order_id)
            return super().place_market_buy(ticker, amount_usd, client_order_id)

        def place_market_sell(self, ticker, quantity, client_order_id):
            self.client_order_ids.append(client_order_id)
            return super().place_market_sell(ticker, quantity, client_order_id)

    toss = CloseToss()
    monkeypatch.setattr(main_module, "TossClient", lambda *a, **k: toss)
    messages = []
    monkeypatch.setattr(main_module, "send_telegram_message", lambda config, text: messages.append(text))

    sig_dir = tmp_path / "data" / "signals"
    sig_dir.mkdir(parents=True, exist_ok=True)
    if signals is not None:
        (sig_dir / "2026-12-10-close.json").write_text(json.dumps({
            "schema_version": 1, "run_date": "2026-12-10", "session": "close",
            "generated_at": (clock[0] - timedelta(minutes=30)).isoformat(),
            "valid_until": clock[0].replace(hour=14, minute=50).isoformat(),
            "signals": signals,
        }), encoding="utf-8")
    return toss, messages


def _open_session_bought(ticker):
    conn = init_db(main_module.DB_PATH)
    mark_run_started(conn, "2026-12-10")
    record_order(conn, "2026-12-10", ticker, "BUY", 100.0, True, "approved")
    mark_order_placed(conn, "2026-12-10", ticker, "BUY", "order-open")
    state_module.mark_run_completed(conn, "2026-12-10")
    conn.close()


def _run_status(key):
    conn = init_db(main_module.DB_PATH)
    row = conn.execute("SELECT status FROM runs WHERE run_date = ?", (key,)).fetchone()
    conn.close()
    return row and row[0]


def test_close_session_uses_us_trade_date_and_own_run_key(monkeypatch, tmp_path):
    _open_session_bought("AMD")  # 오전 세션 완료 -- 마감 전 세션을 막지 않아야 한다
    toss, messages = _close_mode(monkeypatch, tmp_path, [
        {"ticker": "NVTS", "action": "SELL", "rating": "Sell"},
        {"ticker": "AAPL", "action": "BUY", "rating": "Buy"},
    ])

    main_module.run(dry_run=False, session="close")

    assert toss.orders == [("SELL", "NVTS", "20"), ("BUY", "AAPL", 950.0)]
    assert toss.client_order_ids == ["2026-12-10-close-NVTS-SELL", "2026-12-10-close-AAPL-BUY"]
    assert _run_status("2026-12-10-close") == "completed"
    assert _run_status("2026-12-10") == "completed"
    assert any(m.startswith("[2026-12-10-close] 자동매매 결과") for m in messages)

    toss.orders.clear()
    main_module.run(dry_run=False, session="close")  # 같은 세션 재실행은 막힌다
    assert toss.orders == []
    assert any("이미 완료" in m for m in messages)


def test_open_session_not_blocked_by_completed_close_session(monkeypatch):
    run_date = main_module.date.today().isoformat()
    conn = init_db(main_module.DB_PATH)
    mark_run_started(conn, run_date + "-close")
    record_order(conn, run_date + "-close", "AAPL", "BUY", 100.0, True, "approved")
    mark_order_placed(conn, run_date + "-close", "AAPL", "BUY", "order-close")
    state_module.mark_run_completed(conn, run_date + "-close")
    conn.close()
    toss = FakeTossClient()
    monkeypatch.setattr(main_module, "TossClient", lambda *a, **k: toss)

    main_module.run(dry_run=False)

    assert [o[1] for o in toss.orders] == ["AAPL", "MSFT"]  # 다른 세션의 주문 기록에 막히지 않음


def test_close_session_blocks_tickers_traded_in_open_session(monkeypatch, tmp_path):
    _open_session_bought("AAPL")
    toss, messages = _close_mode(monkeypatch, tmp_path, [
        {"ticker": "AAPL", "action": "BUY", "rating": "Buy"},  # 오전에 산 종목 재매수 -> 차단
        {"ticker": "MSFT", "action": "BUY", "rating": "Buy"},
    ])

    main_module.run(dry_run=False, session="close")

    assert toss.orders == [("BUY", "MSFT", 950.0)]
    assert any("AAPL BUY: 거부 (traded_in_open_session)" in m for m in messages)


def test_close_session_guard_can_be_disabled(monkeypatch, tmp_path):
    _open_session_bought("AAPL")
    toss, _ = _close_mode(monkeypatch, tmp_path, [{"ticker": "AAPL", "action": "BUY", "rating": "Buy"}],
                          close_block_open_traded=False)

    main_module.run(dry_run=False, session="close")

    assert toss.orders == [("BUY", "AAPL", 950.0)]


def test_close_session_skips_on_holiday_or_half_day(monkeypatch, tmp_path):
    toss, messages = _close_mode(monkeypatch, tmp_path, [{"ticker": "AAPL", "action": "BUY", "rating": "Buy"}],
                                 window=False)

    main_module.run(dry_run=False, session="close")

    assert toss.orders == []
    assert any("휴장일" in m for m in messages)
    assert _run_status("2026-12-10-close") == "completed"


def test_close_session_skips_when_started_past_cutoff(monkeypatch, tmp_path):
    toss, messages = _close_mode(monkeypatch, tmp_path, [{"ticker": "AAPL", "action": "BUY", "rating": "Buy"}],
                                 clock_et=(14, 56))

    main_module.run(dry_run=False, session="close")

    assert toss.orders == []


def test_close_session_places_no_orders_if_cutoff_passes_before_orders(monkeypatch, tmp_path):
    toss, messages = _close_mode(monkeypatch, tmp_path, [{"ticker": "AAPL", "action": "BUY", "rating": "Buy"}],
                                 after_wait=(14, 56))

    main_module.run(dry_run=False, session="close")

    assert toss.orders == []
    assert any("장 마감이 임박" in m for m in messages)


def test_close_session_ignores_morning_file(monkeypatch, tmp_path):
    import json

    toss, messages = _close_mode(monkeypatch, tmp_path, None)
    (tmp_path / "data" / "signals" / "2026-12-10.json").write_text(json.dumps({"signals": []}), encoding="utf-8")

    main_module.run(dry_run=False, session="close")

    assert toss.orders == []
    assert any("신호 파일 거부" in m and "2026-12-10-close.json" in m for m in messages)


def test_close_session_requires_file_mode(monkeypatch, tmp_path):
    toss, messages = _close_mode(monkeypatch, tmp_path, [], analysis_source="api")

    main_module.run(dry_run=False, session="close")

    assert toss.orders == []
    assert any("file 에서만" in m for m in messages)


def test_close_session_skips_long_trades_when_regime_is_risk_off(monkeypatch, tmp_path):
    conn = init_db(main_module.DB_PATH)
    state_module.set_regime(conn, "risk_off", "2026-12-01")
    conn.close()
    monkeypatch.setattr(main_module.regime_module, "fetch_regime_data",
                        lambda *a: (_ for _ in ()).throw(AssertionError("close 세션은 레짐 판정 안 함")))
    toss, messages = _close_mode(monkeypatch, tmp_path, [{"ticker": "AAPL", "action": "BUY", "rating": "Buy"}],
                                 regime_switch=RegimeSwitchConfig(enabled=True))

    main_module.run(dry_run=False, session="close")

    assert toss.orders == []
    assert any("risk_off" in m for m in messages)


def test_wait_until_trade_time_follows_dst(monkeypatch):
    # 14:45 ET 까지 대기: KST 04:30 트리거 기준 EST(12월)는 15분, EDT(7월)는 이미 15:30 ET 라 대기 없음
    # (EDT 땐 트리거를 KST 03:30 으로 당겨야 한다 -- README)
    monkeypatch.setattr(main_module, "_wait_until_trade_time", REAL_WAIT_UNTIL_TRADE_TIME)
    from datetime import datetime as real_datetime
    from zoneinfo import ZoneInfo

    slept = []
    monkeypatch.setattr(main_module.time, "sleep", lambda s: slept.append(s))
    kst_0430 = lambda y, mo, d: real_datetime(y, mo, d, 4, 30, tzinfo=ZoneInfo("Asia/Seoul"))
    for kst in (kst_0430(2026, 12, 11), kst_0430(2026, 7, 10)):
        monkeypatch.setattr(main_module, "datetime",
                            type("FakeDT", (real_datetime,), {"now": staticmethod(lambda tz, k=kst: k.astimezone(tz))}))
        main_module._wait_until_trade_time("14:45")

    assert slept == [15 * 60]


def _real_calendar(monkeypatch, toss, today, previous):
    """CloseToss 의 가짜 장 시간 대신 실제 TossClient 의 장 선택 코드를 가짜 응답으로 돌린다."""
    import orchestrator.toss_client as toss_client_module

    def day(hours):
        return {"regularMarket": hours and dict(zip(("startTime", "endTime"), hours))}

    client = toss_client_module.TossClient("id", "secret")
    monkeypatch.setattr(toss_client_module, "datetime", main_module.datetime)  # 같은 가짜 시계
    monkeypatch.setattr(client, "_get_access_token", lambda: "tok")
    monkeypatch.setattr(client, "_request", lambda *a, **k: {
        "result": {"today": day(today), "previousBusinessDay": day(previous)}})
    monkeypatch.setattr(toss, "us_regular_market_window", client.us_regular_market_window, raising=False)


# 세션 시작 2026-12-10 14:30 EST = 2026-12-11 04:30 KST
TONIGHT = ("2026-12-11T23:30:00+09:00", "2026-12-12T06:00:00+09:00")
IN_PROGRESS = ("2026-12-10T23:30:00+09:00", "2026-12-11T06:00:00+09:00")
HALF_DAY = ("2026-12-10T23:30:00+09:00", "2026-12-11T03:00:00+09:00")


def test_close_session_trades_market_listed_as_previous_business_day(monkeypatch, tmp_path):
    toss, _ = _close_mode(monkeypatch, tmp_path, [{"ticker": "AAPL", "action": "BUY", "rating": "Buy"}],
                          clock_et=(14, 30), after_wait=(14, 45))
    _real_calendar(monkeypatch, toss, TONIGHT, IN_PROGRESS)

    main_module.run(dry_run=False, session="close")

    assert toss.orders == [("BUY", "AAPL", 950.0)]


@pytest.mark.parametrize("today, previous, hours", [
    (TONIGHT, HALF_DAY, "정규장 12-11 09:30~12-11 16:00 ET"),
    (TONIGHT, None, "정규장 12-11 09:30~12-11 16:00 ET"),
    (None, HALF_DAY, "열리는 정규장 없음"),
])
def test_close_session_skip_reason_is_logged(monkeypatch, tmp_path, capsys, today, previous, hours):
    toss, messages = _close_mode(monkeypatch, tmp_path, [{"ticker": "AAPL", "action": "BUY", "rating": "Buy"}],
                                 clock_et=(14, 30))
    _real_calendar(monkeypatch, toss, today, previous)

    main_module.run(dry_run=False, session="close")

    assert toss.orders == []
    skip = next(m for m in messages if "마감 전 세션을 건너뜁니다" in m)
    assert "현재 2026-12-10 14:30 EST" in skip and hours in skip
    out = capsys.readouterr().out
    assert skip in out
    out.encode("cp949")  # 리다이렉트된 로그의 기본 인코딩(한국어 Windows)에서도 출력이 죽지 않아야 한다


def test_cutoff_before_orders_is_logged(monkeypatch, tmp_path, capsys):
    _close_mode(monkeypatch, tmp_path, [{"ticker": "AAPL", "action": "BUY", "rating": "Buy"}], after_wait=(14, 56))

    main_module.run(dry_run=False, session="close")

    out = capsys.readouterr().out
    assert "장 마감이 임박" in out and "14:56 EST" in out and "12-10 16:00 ET" in out


def test_other_skips_are_logged(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(FakeTossClient, "is_us_market_open_today", lambda self: False)
    main_module.run(dry_run=False)
    assert "휴장일" in capsys.readouterr().out
    main_module.run(dry_run=False)
    assert "이미 완료" in capsys.readouterr().out
    (tmp_path / "STOP").write_text("stop")
    main_module.run(dry_run=False)
    assert "STOP 파일" in capsys.readouterr().out


def test_order_results_are_logged_to_stdout(monkeypatch, capsys):
    class HalfFailingTossClient(FakeTossClient):
        def place_market_buy(self, ticker, amount_usd, client_order_id):
            if ticker == "AAPL":
                raise TossApiError(422, "amount-order-outside-regular-hours", "outside hours")
            return {"orderId": "ord-77", "clientOrderId": client_order_id}

    monkeypatch.setattr(main_module, "TossClient", HalfFailingTossClient)

    main_module.run(dry_run=False)

    out = capsys.readouterr().out
    assert "- AAPL BUY" in out and "- MSFT BUY" in out
    assert "주문 실패 (토스 API 오류)" in out and "amount-order-outside-regular-hours" in out
    assert "주문 접수 (주문번호 ord-77)" in out


def test_summary_is_logged_even_if_telegram_send_raises(monkeypatch, capsys):
    def boom(config, text):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(main_module, "send_telegram_message", boom)

    with pytest.raises(RuntimeError):
        main_module.run(dry_run=False)

    out = capsys.readouterr().out
    assert "자동매매 결과" in out and "주문 접수 (주문번호 1)" in out


def test_main_survives_characters_missing_from_cp949(monkeypatch):
    import io
    import sys

    monkeypatch.setattr(
        main_module, "run_analysis", lambda ticker, run_date: ("BUY", "급등 \U0001F680 \u2014 \u2013", "Buy")
    )
    raw = io.BytesIO()
    cp949_stdout = io.TextIOWrapper(raw, encoding="cp949")
    monkeypatch.setattr(sys, "stdout", cp949_stdout)
    monkeypatch.setattr(sys, "argv", ["orchestrator.main"])

    main_module.main()  # UnicodeEncodeError 없이 끝나야 함
    cp949_stdout.flush()

    out = raw.getvalue().decode("cp949")
    assert "급등 ?" in out and "주문 접수" in out


@pytest.mark.parametrize("clock_et, market_end, ok", [
    ((14, 45), 16, True),    # 평일 14:45 ET 정상
    ((14, 54), 16, True),
    ((14, 55), 16, False),   # cutoff_et 14:55
    ((11, 59), 13, True),    # 반일장(13:00 마감): 금액 주문 마감 12:00 ET
    ((12, 0), 13, False),
    ((14, 45), 13, False),   # 반일장엔 14:45 대기 시각이 이미 장 밖
])
def test_close_window_requires_one_hour_before_market_end(monkeypatch, tmp_path, clock_et, market_end, ok):
    toss, _ = _close_mode(monkeypatch, tmp_path, [], clock_et=clock_et)
    day = main_module.datetime(2026, 12, 10, tzinfo=main_module.ET)
    monkeypatch.setattr(toss, "us_regular_market_window",
                        lambda: (day.replace(hour=9, minute=30), day.replace(hour=market_end)), raising=False)

    problem = main_module._close_window_problem(toss, main_module.load_config())

    assert (problem is None) == ok
    if not ok:
        assert "장 끝 60분 전" in problem


def test_close_session_half_day_skips_with_logged_reason(monkeypatch, tmp_path, capsys):
    toss, messages = _close_mode(monkeypatch, tmp_path, [{"ticker": "AAPL", "action": "BUY", "rating": "Buy"}],
                                 clock_et=(12, 30))
    day = main_module.datetime(2026, 12, 10, tzinfo=main_module.ET)
    monkeypatch.setattr(toss, "us_regular_market_window",
                        lambda: (day.replace(hour=9, minute=30), day.replace(hour=13)), raising=False)

    main_module.run(dry_run=False, session="close")

    assert toss.orders == []
    assert "마감 전 세션을 건너뜁니다" in capsys.readouterr().out
