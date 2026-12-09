# 분석 신호 파일 스키마 (`analysis.source: file`)

orchestrator 는 매일 `data/signals/<YYYY-MM-DD>.json` 하나를 읽어 종목별 매매 신호로 쓴다
(`orchestrator/signal_file.py`). 롤백은 `config.yaml` 의 `analysis.source: api`.

## 일정
- 봇 입력: `scripts/dump_market_data.py` → `data/market/<date>.json` (OHLCV 30일, SMA20/50/200, RSI14, MACD, 52주 고저, 뉴스 헤드라인, QQQ/VIX 레짐 데이터).
- 신호 파일은 **KST 22:30(orchestrator 시작) 이전**에 완성돼 있어야 한다. 늦으면 그날 매매 0건 + 텔레그램 경고.
- 쓰기는 원자적으로: `<date>.json.tmp` 에 쓴 뒤 `<date>.json` 으로 rename.
- `<date>` 는 실행 호스트의 한국 날짜 = 그날 밤 열리는 미국 거래일.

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
- `signals` 에는 watchlist 종목마다 정확히 1개. watchlist 밖 종목은 무시된다.
- `confidence`, `data_as_of`, `generator` 는 현재 기록용(검증·배분에 쓰지 않음). `data_as_of` 는 직전 종가 날짜를 적는다.
- `reasoning` 은 텔레그램에 그대로 표시된다.

## rating ↔ action (불일치면 거부)
| rating | action | BUY 배분 가중치 |
|---|---|---|
| Buy | BUY | 2 |
| Overweight | BUY | 1 |
| Hold | HOLD | – |
| Underweight | SELL | – |
| Sell | SELL | – |

## valid_until 권장값
그날 매매 시각(09:31 ET) 직후. EST 기간 `<run_date>T14:45:00Z`, EDT 기간 `<run_date>T13:45:00Z` 정도.
매매는 분석 후 trade_time_et 까지 기다렸다 나가지만, 파일 검증은 분석 단계(22:30 KST 직후)에 한 번만 한다.

## 거부 조건 (그 종목 주문 없음 + 텔레그램 경고)
파일 없음 · JSON 파싱 실패 · `schema_version` ≠ 1 · `run_date` ≠ 오늘 · 현재 > `valid_until` ·
`generated_at` 이 12시간 초과 · `action`/`rating` 이 위 enum 밖 · rating/action 모순 ·
watchlist 종목이 없음 또는 중복. 매 읽기마다 파일 sha256 이 로그(`[signal-file]`)에 남는다.
