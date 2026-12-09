"""분석 봇용 시장 데이터 덤프 -> data/market/<YYYY-MM-DD>.json

watchlist 종목의 최근 OHLCV, 기술지표(SMA20/50/200, RSI14, MACD 12/26/9),
최근 뉴스 헤드라인, 레짐용 QQQ SMA + VIX 를 yfinance 로 받아 쓴다.
Toss 계좌 정보와 비밀값(.env)은 읽지도 쓰지도 않는다.

    E:\\MyProject\\venv\\Scripts\\python.exe scripts\\dump_market_data.py [YYYY-MM-DD]
(저장소 루트에서 실행. 날짜 생략 시 오늘 로컬 날짜)
"""

import json
import os
import sys
from datetime import date, datetime, timezone

import yaml
import yfinance as yf

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

sys.path.insert(0, ".")
from orchestrator.config import _active_extra_watchlist
from orchestrator.regime import fetch_regime_data

OHLCV_DAYS = 30
NEWS_LIMIT = 10


def indicators(close):
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + gain / loss)
    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    signal = macd.ewm(span=9, adjust=False).mean()
    last = lambda s: None if s.isna().iloc[-1] else round(float(s.iloc[-1]), 4)
    return {
        "sma20": last(close.rolling(20).mean()),
        "sma50": last(close.rolling(50).mean()),
        "sma200": last(close.rolling(200).mean()),
        "rsi14": last(rsi),
        "macd": last(macd),
        "macd_signal": last(signal),
        "macd_hist": last(macd - signal),
        "high_52w": round(float(close.iloc[-252:].max()), 4),
        "low_52w": round(float(close.iloc[-252:].min()), 4),
    }


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat() if epoch else None


def headlines(t):
    try:
        items = t.news or []
    except Exception:  # Ticker.news 엔드포인트가 막힐 때가 있다 -- 검색 API 로 대체
        items = yf.Search(t.ticker, news_count=NEWS_LIMIT).news or []
    out = []
    for item in items[:NEWS_LIMIT]:
        c = item.get("content", item)  # yfinance 1.x 는 content 아래, 구버전은 평면
        out.append({
            "title": c.get("title"),
            "publisher": (c.get("provider") or {}).get("displayName") or c.get("publisher"),
            "published": c.get("pubDate") or _iso(c.get("providerPublishTime")),
            "url": (c.get("canonicalUrl") or {}).get("url") or c.get("link"),
        })
    return out


def ticker_data(symbol):
    t = yf.Ticker(symbol)
    hist = t.history(period="400d")
    if hist.empty:
        raise ValueError("시세 없음")
    ohlcv = [
        {"date": idx.date().isoformat(), "open": round(float(r.Open), 4), "high": round(float(r.High), 4),
         "low": round(float(r.Low), 4), "close": round(float(r.Close), 4), "volume": int(r.Volume)}
        for idx, r in hist.tail(OHLCV_DAYS).iterrows()
    ]
    try:
        news = headlines(t)
    except Exception as exc:
        news = [{"error": str(exc)}]
    return {"data_as_of": ohlcv[-1]["date"], "ohlcv": ohlcv, "indicators": indicators(hist["Close"]), "news": news}


def main():
    run_date = sys.argv[1] if len(sys.argv) > 1 else date.today().isoformat()
    with open("config.yaml", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    watchlist = raw["watchlist"] + _active_extra_watchlist(raw, run_date)
    rs = raw.get("regime_switch") or {}

    tickers = {}
    for symbol in watchlist:
        try:
            tickers[symbol] = ticker_data(symbol)
        except Exception as exc:
            tickers[symbol] = {"error": str(exc)}
            print(f"[dump] {symbol} 실패: {exc}", file=sys.stderr)

    regime = fetch_regime_data(rs.get("proxy_ticker", "QQQ"), rs.get("sma_long", 200), rs.get("sma_short", 50))
    doc = {
        "run_date": run_date,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tickers": tickers,
        "regime": None if regime is None else {"proxy_ticker": rs.get("proxy_ticker", "QQQ"), **vars(regime)},
    }
    os.makedirs(os.path.join("data", "market"), exist_ok=True)
    path = os.path.join("data", "market", f"{run_date}.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)
    print(os.path.abspath(path))
    return 1 if any("error" in v for v in tickers.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
