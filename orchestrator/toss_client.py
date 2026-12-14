import json
import time
from datetime import datetime, timezone

import requests

from orchestrator.risk_engine import AccountState


def daily_pnl_pct_by_ticker(items):
    """holdings items -> {symbol: 당일 손익률(%)}. 값이 없는 종목은 빠진다."""
    rates = {}
    for item in items:
        rate = (item.get("dailyProfitLoss") or {}).get("rate")
        if rate is not None:
            rates[item["symbol"]] = float(rate) * 100
    return rates


def _regular_market(day):
    """장 일정의 하루 -> 정규장 (시작, 끝) aware datetime, 휴장이면 None. 형식이 깨졌으면 예외."""
    market = day["regularMarket"]
    if market is None:
        return None
    start, end = (datetime.fromisoformat(market[key]) for key in ("startTime", "endTime"))
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError(f"장 시간에 시간대가 없음: {market}")
    return start, end


class TossApiError(Exception):
    def __init__(self, status_code, code, message):
        self.status_code = status_code
        self.code = code
        super().__init__(f"Toss API error {status_code} {code}: {message}")


class TossClient:
    BASE_URL = "https://openapi.tossinvest.com"
    MAX_RETRIES = 2
    RATE_LIMIT_SLEEP_SECONDS = 2.0  # 429 는 잠깐 쉬었다 재시도 (12/2 매수 직전 holdings 조회가 429 로 실행 전체가 죽음)
    TIMEOUT_SECONDS = 10

    def __init__(self, client_id, client_secret, session=None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.session = session or requests.Session()
        self._access_token = None
        self._token_expires_at = 0.0
        self._account_seq = None

    def _request(self, method, path, headers=None, params=None, json=None, data=None):
        last_exc = None
        for _ in range(self.MAX_RETRIES + 1):
            try:
                resp = self.session.request(
                    method,
                    f"{self.BASE_URL}{path}",
                    headers=headers,
                    params=params,
                    json=json,
                    data=data,
                    timeout=self.TIMEOUT_SECONDS,
                )
                self._raise_for_status(resp)
                return resp.json()
            except TossApiError as exc:
                if exc.status_code == 429:
                    time.sleep(self.RATE_LIMIT_SLEEP_SECONDS)
                elif exc.status_code < 500:
                    raise
                last_exc = exc
            except requests.RequestException as exc:
                last_exc = exc
        raise last_exc

    @staticmethod
    def _raise_for_status(resp):
        if resp.status_code < 400:
            return
        try:
            body = resp.json()
        except ValueError:
            body = {}
        error = body.get("error")
        if isinstance(error, dict):
            code = error.get("code", "unknown")
            message = error.get("message", resp.text)
        else:
            code = str(error) if error else "unknown"
            message = body.get("error_description", resp.text)
        raise TossApiError(resp.status_code, code, message)

    def _get_access_token(self):
        if self._access_token and time.time() < self._token_expires_at:
            return self._access_token
        body = self._request(
            "POST",
            "/oauth2/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
        )
        self._access_token = body["access_token"]
        self._token_expires_at = time.time() + body["expires_in"] - 60
        return self._access_token

    def _get_account_seq(self):
        if self._account_seq is None:
            body = self._request(
                "GET",
                "/api/v1/accounts",
                headers={"Authorization": f"Bearer {self._get_access_token()}"},
            )
            accounts = body["result"]
            if not accounts:
                raise TossApiError(200, "no-account", "조회된 계좌가 없습니다")
            self._account_seq = accounts[0]["accountSeq"]
        return self._account_seq

    def _auth_headers(self):
        return {
            "Authorization": f"Bearer {self._get_access_token()}",
            "X-Tossinvest-Account": str(self._get_account_seq()),
        }

    def get_account_state(self, watchlist):
        body = self._request("GET", "/api/v1/holdings", headers=self._auth_headers())
        result = body["result"]
        positions_usd = {
            item["symbol"]: float(item["marketValue"]["amount"])
            for item in result["items"]
            if item["symbol"] in watchlist
        }
        daily_pnl_pct = float(result["dailyProfitLoss"]["rate"]) * 100
        return AccountState(
            positions_usd=positions_usd,
            daily_pnl_pct=daily_pnl_pct,
            daily_pnl_pct_by_ticker=daily_pnl_pct_by_ticker(result["items"]),
        )

    def get_holdings(self):
        """watchlist 와 무관하게 계좌의 전체 보유 종목 items 를 반환한다."""
        body = self._request("GET", "/api/v1/holdings", headers=self._auth_headers())
        return body["result"]["items"]

    def is_us_market_open_today(self):
        """오전 세션용: 응답의 today(한국 날짜)에 정규장이 열리는가. 오전 세션은 신호·주문을 KST 날짜로
        묶으므로, 자정 넘어 늦게 돌아도 전날 장(previousBusinessDay)은 보지 않는다."""
        return self._us_regular_markets()[0] is not None

    def us_regular_market_window(self):
        """지금 열려 있는 미국 정규장 (시작, 끝) aware datetime. 열린 장이 없으면 today 의 정규장, 휴장이면 None.
        반일장은 endTime 이 이르다.

        today 는 한국 날짜 기준이라 KST 새벽에는 그날 밤 열릴 장이고, 진행 중인 장은 previousBusinessDay 에 있다."""
        today, previous = self._us_regular_markets()
        now = datetime.now(timezone.utc)
        for window in (today, previous):
            if window and window[0] <= now < window[1]:
                return window
        return today

    def _us_regular_markets(self):
        """장 일정의 (today, previousBusinessDay) 정규장. today 가 깨졌으면 예외(주문 없이 실패),
        previousBusinessDay 가 없거나 깨졌으면 None(진행 중인 장 없음)으로 본다."""
        body = self._request(
            "GET",
            "/api/v1/market-calendar/US",
            headers={"Authorization": f"Bearer {self._get_access_token()}"},
        )
        today, previous = body["result"]["today"], body["result"].get("previousBusinessDay")
        print("[market-calendar] " + json.dumps({"today": today, "previousBusinessDay": previous}), flush=True)
        try:
            previous = _regular_market(previous)
        except (KeyError, TypeError, ValueError):
            previous = None
        return _regular_market(today), previous

    def get_holding_quantity(self, ticker):
        body = self._request(
            "GET", "/api/v1/holdings", headers=self._auth_headers(), params={"symbol": ticker}
        )
        items = body["result"]["items"]
        return items[0]["quantity"] if items else "0"

    def get_purchasing_power_usd(self):
        """현금 기반 매수 가능 금액(USD)을 반환한다. GET /api/v1/buying-power?currency=USD."""
        body = self._request(
            "GET",
            "/api/v1/buying-power",
            headers=self._auth_headers(),
            params={"currency": "USD"},
        )
        return float(body["result"]["cashBuyingPower"])

    def place_market_buy(self, ticker, amount_usd, client_order_id):
        return self._place_order(
            {
                "clientOrderId": client_order_id,
                "symbol": ticker,
                "side": "BUY",
                "orderType": "MARKET",
                "orderAmount": f"{amount_usd:.2f}",
            }
        )

    def place_market_sell(self, ticker, quantity, client_order_id):
        return self._place_order(
            {
                "clientOrderId": client_order_id,
                "symbol": ticker,
                "side": "SELL",
                "orderType": "MARKET",
                "quantity": str(quantity),
            }
        )

    def _place_order(self, body):
        result = self._request(
            "POST", "/api/v1/orders", headers=self._auth_headers(), json=body
        )
        return result["result"]
