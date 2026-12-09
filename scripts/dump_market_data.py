"""분석 봇용 시장 데이터 덤프 (yfinance). Toss 계좌 정보와 비밀값(.env)은 쓰지 않는다.

1) 후보 선정: 보유 종목(data/holdings/latest.json) + universe 전체의 종가/지표 요약
       python scripts/dump_market_data.py --candidates   -> data/market/<date>-candidates.json
2) 상세 분석: 고른 종목만 OHLCV 30일, 지표(SMA20/50/200, RSI14, MACD, 52주 고저), 뉴스 헤드라인
       python scripts/dump_market_data.py AVGO MSFT ...  -> data/market/<date>.json
둘 다 레짐용 QQQ SMA + VIX 를 붙인다. 저장소 루트에서 실행, --date 생략 시 오늘 로컬 날짜.
"""

import argparse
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
from orchestrator.regime import fetch_regime_data
from orchestrator.signal_file import HOLDINGS_PATH, read_universe, recent_tickers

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


def candidates(symbols):
    """후보 선정용 요약: 한 번에 일괄 다운로드, 종목별 최근 종가 + 지표만 (OHLCV/뉴스 없음)."""
    closes = yf.download(sorted(symbols), period="400d", auto_adjust=True, progress=False)["Close"]
    out = {}
    for symbol in sorted(symbols):
        close = closes[symbol].dropna() if symbol in closes else None
        if close is None or close.empty:
            out[symbol] = {"error": "시세 없음"}
            continue
        out[symbol] = {"data_as_of": close.index[-1].date().isoformat(),
                       "close": round(float(close.iloc[-1]), 4), "indicators": indicators(close)}
    return out


def read_held():
    try:
        with open(HOLDINGS_PATH, encoding="utf-8") as f:
            return json.load(f)["tickers"]
    except (OSError, ValueError, KeyError) as exc:
        print(f"[dump] 보유 종목 파일을 읽지 못함 ({HOLDINGS_PATH}): {exc}", file=sys.stderr)
        return []


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tickers", nargs="*", help="상세 덤프할 티커 (OHLCV/지표/뉴스)")
    parser.add_argument("--candidates", action="store_true",
                        help="보유 종목 + universe 전체 요약 덤프 -> <date>-candidates.json")
    parser.add_argument("--date", default=date.today().isoformat())
    args = parser.parse_args()
    if bool(args.tickers) == args.candidates:
        parser.error("티커 목록 또는 --candidates 중 하나만 주세요")

    with open("config.yaml", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    rs = raw.get("regime_switch") or {}
    analysis = raw.get("analysis") or {}
    doc = {"run_date": args.date, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    if args.candidates:
        held = read_held()
        universe = read_universe(analysis.get("universe_file", "universe.txt"))
        days = analysis.get("recent_days", 5)
        doc["held"] = held
        doc["rotating_slots"] = analysis.get("rotating_slots")
        doc["recently_analyzed"] = sorted(recent_tickers(args.date, days) - set(held))
        doc["tickers"] = tickers = candidates(set(held) | universe)
        name = f"{args.date}-candidates.json"
    else:
        tickers = {}
        for symbol in args.tickers:
            try:
                tickers[symbol] = ticker_data(symbol)
            except Exception as exc:
                tickers[symbol] = {"error": str(exc)}
                print(f"[dump] {symbol} 실패: {exc}", file=sys.stderr)
        doc["tickers"] = tickers
        name = f"{args.date}.json"

    regime = fetch_regime_data(rs.get("proxy_ticker", "QQQ"), rs.get("sma_long", 200), rs.get("sma_short", 50))
    doc["regime"] = None if regime is None else {"proxy_ticker": rs.get("proxy_ticker", "QQQ"), **vars(regime)}
    os.makedirs(os.path.join("data", "market"), exist_ok=True)
    path = os.path.join("data", "market", name)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)
    print(os.path.abspath(path))
    return 1 if any("error" in v for v in tickers.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
