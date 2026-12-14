from datetime import datetime
from unittest.mock import Mock

import pytest
import requests

import orchestrator.toss_client as toss_client_module
from orchestrator.toss_client import TossApiError, TossClient


def mock_response(status_code, json_body):
    resp = Mock()
    resp.status_code = status_code
    resp.json.return_value = json_body
    resp.text = str(json_body)
    return resp


def make_client(session):
    return TossClient("client-id", "client-secret", session=session)


def test_get_account_state_fetches_token_account_and_holdings():
    session = Mock()
    session.request.side_effect = [
        mock_response(200, {"access_token": "tok", "token_type": "Bearer", "expires_in": 86400}),
        mock_response(200, {"result": [{"accountNo": "1", "accountSeq": 42, "accountType": "BROKERAGE"}]}),
        mock_response(
            200,
            {
                "result": {
                    "dailyProfitLoss": {"amount": "100", "rate": "-0.0125"},
                    "items": [
                        {"symbol": "AAPL", "quantity": "10", "marketValue": {"purchaseAmount": "1800", "amount": "1850", "amountAfterCost": "1845"}},
                        {"symbol": "TSLA", "quantity": "5", "marketValue": {"purchaseAmount": "900", "amount": "950", "amountAfterCost": "945"}},
                    ],
                }
            },
        ),
    ]
    client = make_client(session)

    account = client.get_account_state(watchlist=["AAPL", "MSFT"])

    assert account.positions_usd == {"AAPL": 1850.0}  # TSLA는 watchlist 밖이라 제외
    assert account.daily_pnl_pct == pytest.approx(-1.25)

    token_call = session.request.call_args_list[0]
    assert token_call.args[0] == "POST"
    assert token_call.args[1] == "https://openapi.tossinvest.com/oauth2/token"

    holdings_call = session.request.call_args_list[2]
    assert holdings_call.kwargs["headers"]["Authorization"] == "Bearer tok"
    assert holdings_call.kwargs["headers"]["X-Tossinvest-Account"] == "42"


def test_place_market_buy_sends_order_amount():
    session = Mock()
    session.request.side_effect = [
        mock_response(200, {"access_token": "tok", "token_type": "Bearer", "expires_in": 86400}),
        mock_response(200, {"result": [{"accountNo": "1", "accountSeq": 42, "accountType": "BROKERAGE"}]}),
        mock_response(200, {"result": {"orderId": "order-1", "clientOrderId": "cid-1"}}),
    ]
    client = make_client(session)

    result = client.place_market_buy("AAPL", 100.0, "cid-1")

    assert result == {"orderId": "order-1", "clientOrderId": "cid-1"}
    order_call = session.request.call_args_list[2]
    assert order_call.kwargs["json"] == {
        "clientOrderId": "cid-1",
        "symbol": "AAPL",
        "side": "BUY",
        "orderType": "MARKET",
        "orderAmount": "100.00",
    }


def test_get_holding_quantity_returns_raw_string_unconverted():
    session = Mock()
    session.request.side_effect = [
        mock_response(200, {"access_token": "tok", "token_type": "Bearer", "expires_in": 86400}),
        mock_response(200, {"result": [{"accountNo": "1", "accountSeq": 42, "accountType": "BROKERAGE"}]}),
        mock_response(200, {"result": {"items": [{"symbol": "AAPL", "quantity": "10.0"}]}}),
    ]
    client = make_client(session)

    quantity = client.get_holding_quantity("AAPL")

    assert quantity == "10.0"


def test_get_purchasing_power_usd_parses_amount():
    session = Mock()
    session.request.side_effect = [
        mock_response(200, {"access_token": "tok", "token_type": "Bearer", "expires_in": 86400}),
        mock_response(200, {"result": [{"accountNo": "1", "accountSeq": 42, "accountType": "BROKERAGE"}]}),
        mock_response(200, {"result": {"currency": "USD", "cashBuyingPower": "1234.56"}}),
    ]
    client = make_client(session)

    assert client.get_purchasing_power_usd() == 1234.56

    order_info_call = session.request.call_args_list[2]
    assert order_info_call.args[0] == "GET"
    assert order_info_call.args[1] == "https://openapi.tossinvest.com/api/v1/buying-power"
    assert order_info_call.kwargs["headers"]["Authorization"] == "Bearer tok"
    assert order_info_call.kwargs["params"] == {"currency": "USD"}


def test_place_market_sell_sends_quantity_unmodified():
    session = Mock()
    session.request.side_effect = [
        mock_response(200, {"access_token": "tok", "token_type": "Bearer", "expires_in": 86400}),
        mock_response(200, {"result": [{"accountNo": "1", "accountSeq": 42, "accountType": "BROKERAGE"}]}),
        mock_response(200, {"result": {"orderId": "order-2", "clientOrderId": "cid-2"}}),
    ]
    client = make_client(session)

    result = client.place_market_sell("AAPL", "10.0", "cid-2")

    assert result == {"orderId": "order-2", "clientOrderId": "cid-2"}
    order_call = session.request.call_args_list[2]
    assert order_call.kwargs["json"] == {
        "clientOrderId": "cid-2",
        "symbol": "AAPL",
        "side": "SELL",
        "orderType": "MARKET",
        "quantity": "10.0",
    }


def test_is_us_market_open_today_true_when_regular_market_present():
    session = Mock()
    session.request.side_effect = [
        mock_response(200, {"access_token": "tok", "token_type": "Bearer", "expires_in": 86400}),
        mock_response(
            200,
            {
                "result": {
                    "today": {
                        "date": "2026-03-25",
                        "regularMarket": {
                            "startTime": "2026-03-25T22:30:00+09:00",
                            "endTime": "2026-03-26T05:00:00+09:00",
                        },
                    }
                }
            },
        ),
    ]
    client = make_client(session)

    assert client.is_us_market_open_today() is True

    calendar_call = session.request.call_args_list[1]
    assert calendar_call.args[0] == "GET"
    assert calendar_call.args[1] == "https://openapi.tossinvest.com/api/v1/market-calendar/US"
    # 계좌 컨텍스트가 필요 없는 엔드포인트라 X-Tossinvest-Account 헤더가 없어야 함
    assert "X-Tossinvest-Account" not in calendar_call.kwargs["headers"]


def test_is_us_market_open_today_false_on_holiday():
    session = Mock()
    session.request.side_effect = [
        mock_response(200, {"access_token": "tok", "token_type": "Bearer", "expires_in": 86400}),
        mock_response(
            200,
            {"result": {"today": {"date": "2026-07-04", "regularMarket": None}}},
        ),
    ]
    client = make_client(session)

    assert client.is_us_market_open_today() is False


def test_4xx_error_is_not_retried():
    session = Mock()
    session.request.return_value = mock_response(
        400, {"error": {"code": "invalid-request", "message": "bad field"}}
    )
    client = make_client(session)

    with pytest.raises(TossApiError):
        client._get_access_token()

    assert session.request.call_count == 1


def test_5xx_error_is_retried_up_to_max_then_raises():
    session = Mock()
    session.request.side_effect = requests.ConnectionError("boom")
    client = make_client(session)

    with pytest.raises(requests.ConnectionError):
        client._get_access_token()

    assert session.request.call_count == TossClient.MAX_RETRIES + 1


def test_429_is_retried_after_sleep(monkeypatch):
    monkeypatch.setattr(TossClient, "RATE_LIMIT_SLEEP_SECONDS", 0)
    session = Mock()
    session.request.side_effect = [
        mock_response(429, {"error": {"code": "rate-limit-exceeded", "message": "slow down"}}),
        mock_response(200, {"access_token": "tok", "expires_in": 3600}),
    ]
    client = make_client(session)

    assert client._get_access_token() == "tok"
    assert session.request.call_count == 2


def test_us_regular_market_window_returns_aware_times_or_none():
    session = Mock()
    session.request.side_effect = [
        mock_response(200, {"access_token": "tok", "token_type": "Bearer", "expires_in": 86400}),
        mock_response(200, {"result": {"today": {"date": "2026-11-27", "regularMarket": {
            "startTime": "2026-11-27T23:30:00+09:00", "endTime": "2026-11-28T03:00:00+09:00"}}}}),  # 반일장
        mock_response(200, {"result": {"today": {"date": "2026-11-26", "regularMarket": None}}}),
    ]
    client = make_client(session)

    start, end = client.us_regular_market_window()
    assert end.isoformat() == "2026-11-28T03:00:00+09:00" and (end - start).total_seconds() == 3.5 * 3600
    assert client.us_regular_market_window() is None


# --- 장 일정: today 는 한국 날짜 기준이라 KST 새벽에는 진행 중인 장이 previousBusinessDay 에 있다 ---
def _day(start, end):
    return {"date": start[:10], "regularMarket": {"startTime": f"{start}:00+09:00", "endTime": f"{end}:00+09:00"}}


MON = _day("2026-12-14T23:30", "2026-12-15T06:00")
TUE = _day("2026-12-15T23:30", "2026-12-16T06:00")
HOLIDAY = {"date": "2026-12-15", "regularMarket": None}


def _calendar_client(monkeypatch, now_kst, result):
    now = datetime.fromisoformat(f"{now_kst}:00+09:00")
    monkeypatch.setattr(toss_client_module, "datetime",
                        type("FakeDT", (datetime,), {"now": staticmethod(lambda tz: now.astimezone(tz))}))
    client = make_client(Mock())
    monkeypatch.setattr(client, "_get_access_token", lambda: "tok")
    monkeypatch.setattr(client, "_request", lambda *a, **k: {"result": result})
    return client


def _starts(window):
    return window and window[0].isoformat()[:16]


@pytest.mark.parametrize("now_kst, result, expected", [
    # 마감 전 세션 04:30: 진행 중인 장(previousBusinessDay)을 고른다
    ("2026-12-15T04:30", {"today": TUE, "previousBusinessDay": MON}, "2026-12-14T23:30"),
    ("2026-12-15T04:30", {"today": HOLIDAY, "previousBusinessDay": MON}, "2026-12-14T23:30"),
    # 오전 세션 22:30: 열린 장이 없으면 기존처럼 today 의 개장을 기다린다
    ("2026-12-15T22:30", {"today": TUE, "previousBusinessDay": MON}, "2026-12-15T23:30"),
    ("2026-12-15T23:31", {"today": TUE, "previousBusinessDay": MON}, "2026-12-15T23:30"),
    # 경계: 개장 시각은 포함, 폐장 시각은 제외
    ("2026-12-14T23:30", {"today": TUE, "previousBusinessDay": MON}, "2026-12-14T23:30"),
    ("2026-12-15T06:00", {"today": TUE, "previousBusinessDay": MON}, "2026-12-15T23:30"),
    # 조기 폐장(03:00 KST)으로 이미 닫힌 장은 고르지 않는다
    ("2026-12-15T04:30", {"today": TUE, "previousBusinessDay": _day("2026-12-14T23:30", "2026-12-15T03:00")},
     "2026-12-15T23:30"),
    # 휴장 + 열린 장 없음
    ("2026-12-15T22:30", {"today": HOLIDAY, "previousBusinessDay": MON}, None),
    # previousBusinessDay 가 없거나 비었거나 깨졌으면 today 만 본다
    *[("2026-12-15T04:30", {"today": TUE, **prev}, "2026-12-15T23:30") for prev in (
        {}, {"previousBusinessDay": None}, {"previousBusinessDay": {}}, {"previousBusinessDay": HOLIDAY},
        {"previousBusinessDay": {"regularMarket": {}}},
        {"previousBusinessDay": {"regularMarket": {"startTime": "x", "endTime": None}}},
        {"previousBusinessDay": {"regularMarket": {  # 시간대 없는 시각은 믿지 않는다
            "startTime": "2026-12-14T23:30:00", "endTime": "2026-12-15T06:00:00"}}},
    )],
])
def test_us_regular_market_window_picks_session_in_progress(monkeypatch, now_kst, result, expected):
    assert _starts(_calendar_client(monkeypatch, now_kst, result).us_regular_market_window()) == expected


def test_open_session_check_only_looks_at_today(monkeypatch):
    # 오전 세션은 KST 날짜로 신호/주문을 묶는다 -- 휴장일 새벽에 늦게 돌아도 전날 장으로 매매하지 않는다
    result = {"today": HOLIDAY, "previousBusinessDay": MON}
    assert _calendar_client(monkeypatch, "2026-12-15T01:00", result).is_us_market_open_today() is False


def test_market_calendar_response_is_logged(monkeypatch, capsys):
    _calendar_client(monkeypatch, "2026-12-15T04:30",
                     {"today": TUE, "previousBusinessDay": MON}).us_regular_market_window()
    out = capsys.readouterr().out
    assert "[market-calendar]" in out
    assert "2026-12-15T23:30:00+09:00" in out and "2026-12-14T23:30:00+09:00" in out
