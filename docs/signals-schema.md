# 분석 신호 파일 스키마와 봇 절차 (`analysis.source: file`)

orchestrator 는 매일 `data/signals/<YYYY-MM-DD>.json` 하나를 읽어 그날 분석 대상과 종목별 매매 신호를 얻는다
(`orchestrator/signal_file.py`). 롤백은 `config.yaml` 의 `analysis.source: api` (고정 watchlist + TradingAgents 컨테이너).

## 분석 대상 (file 모드, config watchlist 대신)
**그날 분석 대상 = 보유 종목 전부 + 봇이 고른 비보유(회전) 종목.**
- 보유 종목: `data/holdings/latest.json` 의 `tickers` (orchestrator 가 매일 매매 후 갱신, 처음엔 `scripts/dump_holdings.py`).
  orchestrator 는 실행 시점의 실제 Toss 보유 목록을 기준으로 검사한다.
- 비보유 종목: `universe.txt`(`analysis.universe_file`, 기본 Nasdaq-100 ∪ S&P 500, 약 518개) 안에서만 고른다.
- 비보유 종목 수 ≤ `analysis.rotating_slots`(기본 설정 3, 미설정이면 max(3, watchlist 수 − 보유 수)).
- **회전 규칙:** 최근 `analysis.recent_days`(기본 5, 달력일) 안의 신호 파일에 나온 비보유 종목은 다시 고르지 않는다.
  매일 다른 종목을 보기 위한 규칙이고, 어겨도 주문은 막지 않고 경고만 남는다.

## 봇의 매일 절차 (KST 22:30 전에 끝낼 것, 저장소 루트 `E:\MyProject` 에서)
1. `E:\MyProject\venv\Scripts\python.exe scripts\dump_market_data.py --candidates`
   → `data/market/<date>-candidates.json`: `held`, `rotating_slots`, `recently_analyzed`, 보유+universe 전 종목의 종가·지표 요약, 레짐.
2. `held` 는 전부 포함. universe 에서 `recently_analyzed` 를 뺀 종목 중 `rotating_slots` 개 이하를 고른다.
3. `E:\MyProject\venv\Scripts\python.exe scripts\dump_market_data.py <보유 티커들> <고른 티커들>`
   → `data/market/<date>.json`: OHLCV 30일, SMA20/50/200, RSI14, MACD, 52주 고저, 뉴스 헤드라인, 레짐.
4. 판단 후 `data/signals/<date>.json.tmp` 에 쓰고 `data/signals/<date>.json` 으로 rename.

`<date>` 는 실행 호스트의 한국 날짜 = 그날 밤 열리는 미국 거래일. 늦으면 그날 매매 0건 + 텔레그램 경고.

## 스키마 (v1)
```json
{
  "schema_version": 1,
  "run_date": "2026-12-09",
  "generated_at": "2026-12-09T12:50:00Z",
  "valid_until": "2026-12-09T16:00:00Z",
  "generator": "orca-trading-bot",
  "signals": [
    {"ticker": "AVGO", "action": "BUY", "rating": "Overweight",
     "confidence": 0.62, "reasoning": "…", "data_as_of": "2026-12-08"}
  ]
}
```
- 시각은 모두 시간대 포함 ISO 8601 (`Z` 또는 `+09:00`).
- `signals` 에는 보유 종목마다 1개 + 고른 비보유 종목마다 1개. 티커 표기는 yfinance 기준(클래스주 `BRK-B`).
- `confidence`, `data_as_of`, `generator` 는 기록용(검증·배분에 쓰지 않음). `data_as_of` 는 직전 종가 날짜.
- `reasoning` 은 텔레그램에 그대로 표시된다.

## rating ↔ action (불일치면 그 종목 거부)
| rating | action | BUY 배분 가중치 |
|---|---|---|
| Buy | BUY | 2 |
| Overweight | BUY | 1 |
| Hold | HOLD | – |
| Underweight | SELL | – |
| Sell | SELL | – |

## valid_until 권장값
그날 매매 시각(09:31 ET) 직후. EST 기간 `<run_date>T14:45:00Z`, EDT 기간 `<run_date>T13:45:00Z` 정도.
파일 검증은 분석 단계(22:30 KST 직후)에 한 번만 한다.

## 검증 결과
**파일 전체 거부 (그날 매매 없음 + 텔레그램 경고):** 파일 없음 · JSON 파싱 실패 · `schema_version` ≠ 1 ·
`run_date` ≠ 오늘 · 현재 > `valid_until` · `generated_at` 이 12시간 초과 · `signals` 가 리스트 아님 ·
비보유 종목 수 > `rotating_slots` · universe 파일을 못 읽음.

**그 종목만 제외 (경고):** `action`/`rating` 이 enum 밖 · rating/action 모순 · 같은 티커 중복 ·
비보유 종목이 universe 밖.

**보유 종목이 빠지거나 제외되면:** HOLD 처리 + 경고 (매도 판단 누락을 알리기 위해).

**경고만:** 최근 `recent_days` 안에 분석한 비보유 종목 재선정.

매 읽기마다 파일 sha256 이 로그(`[signal-file]`)에 남는다.
