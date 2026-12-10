"""분석 봇용 시장 데이터 덤프 (yfinance). Toss 계좌 정보와 비밀값(.env)은 쓰지 않는다.

1) 후보 선정: 보유 종목(data/holdings/latest.json) + universe 전체의 종가/지표 요약
       python scripts/dump_market_data.py --candidates   -> data/market/<date>-candidates.json
2) 상세 분석: 고른 종목만 OHLCV 30일, 지표(SMA20/50/200, RSI14, MACD, 52주 고저), 뉴스 헤드라인
       python scripts/dump_market_data.py AVGO MSFT ...  -> data/market/<date>.json
3) 마감 전 세션(장중): 위 두 명령에 --intraday 를 붙이면 종목마다 "intraday"(현재가, 전일 종가,
   장중 변동률, 당일 누적 거래량)를 더하고 파일 이름에 -close 를 붙인다.
       python scripts/dump_market_data.py --candidates --intraday -> data/market/<date>-close-candidates.json
       python scripts/dump_market_data.py --intraday AVGO ...     -> data/market/<date>-close.json
   장중엔 yfinance 일봉 마지막 행이 진행 중인 당일 봉이라 지표(SMA/RSI 등)도 현재가 기준이 된다.
모두 레짐용 QQQ SMA + VIX 를 붙인다. 저장소 루트에서 실행. --date 생략 시 오늘 로컬 날짜,
--intraday 면 미국 동부 날짜(= 그날 미국 거래일, KST 로는 다음날 새벽).
"""

import argparse
import json
import os
import sys
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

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


def intraday(close, volume, run_date):
    """장중 실행 시 일봉 마지막 행 = 진행 중인 run_date 당일 봉 -> 현재가/전일 대비/누적 거래량."""
    if len(close) < 2 or close.index[-1].date().isoformat() != run_date:
        return {"error": f"{run_date} 당일 봉 없음 (장 시작 전이거나 휴장)"}
    price, prev = float(close.iloc[-1]), float(close.iloc[-2])
    return {"price": round(price, 4), "prev_close": round(prev, 4),
            "change_pct": round((price / prev - 1) * 100, 2), "volume": int(volume.iloc[-1])}


def ticker_data(symbol, run_date=None):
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
    out = {"data_as_of": ohlcv[-1]["date"], "ohlcv": ohlcv, "indicators": indicators(hist["Close"]), "news": news}
    if run_date:
        out["intraday"] = intraday(hist["Close"], hist["Volume"], run_date)
    return out


def candidates(symbols, run_date=None):
    """후보 선정용 요약: 한 번에 일괄 다운로드, 종목별 최근 종가 + 지표만 (OHLCV/뉴스 없음).
    run_date 를 주면(--intraday) 장중 요약도 붙인다."""
    data = yf.download(sorted(symbols), period="400d", auto_adjust=True, progress=False)
    closes, volumes = data["Close"], data["Volume"]
    out = {}
    for symbol in sorted(symbols):
        close = closes[symbol].dropna() if symbol in closes else None
        if close is None or close.empty:
            out[symbol] = {"error": "시세 없음"}
            continue
        out[symbol] = {"data_as_of": close.index[-1].date().isoformat(),
                       "close": round(float(close.iloc[-1]), 4), "indicators": indicators(close)}
        if run_date:
            out[symbol]["intraday"] = intraday(close, volumes[symbol].reindex(close.index), run_date)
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
    parser.add_argument("--intraday", action="store_true",
                        help="마감 전 세션용: 장중 현재가/변동률/거래량 추가, 파일 이름에 -close")
    parser.add_argument("--date")
    args = parser.parse_args()
    if bool(args.tickers) == args.candidates:
        parser.error("티커 목록 또는 --candidates 중 하나만 주세요")
    if not args.date:
        today = datetime.now(ZoneInfo("America/New_York")).date() if args.intraday else date.today()
        args.date = today.isoformat()
    suffix = "-close" if args.intraday else ""
    live_date = args.date if args.intraday else None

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
        doc["tickers"] = tickers = candidates(set(held) | universe, live_date)
        name = f"{args.date}{suffix}-candidates.json"
    else:
        tickers = {}
        for symbol in args.tickers:
            try:
                tickers[symbol] = ticker_data(symbol, live_date)
            except Exception as exc:
                tickers[symbol] = {"error": str(exc)}
                print(f"[dump] {symbol} 실패: {exc}", file=sys.stderr)
        doc["tickers"] = tickers
        name = f"{args.date}{suffix}.json"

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
