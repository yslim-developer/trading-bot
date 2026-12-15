# 분석 신호 파일 스키마와 봇 절차 (`analysis.source: file`)

orchestrator 는 세션마다 신호 파일 하나를 읽어 그 세션의 분석 대상과 종목별 매매 신호를 얻는다
(`orchestrator/signal_file.py`). 세션은 두 개다:

| 세션 | 신호 파일 | 트리거 (KST) | 매매 시각 | 봇 마감 |
|---|---|---|---|---|
| `open` (기존) | `data/signals/<date>.json` | 22:30 (월~금) | 09:31 ET = KST 23:31(EST) / 22:31(EDT) | KST 22:30 |
| `close` (마감 전) | `data/signals/<date>-close.json` | **04:30 (화~토)** | 14:45 ET = KST 04:45(EST) / 03:45(EDT) | **KST 04:30** |

`<date>` 는 두 세션 모두 **같은 미국 거래일**이다. 마감 전 세션은 KST 로 다음날 새벽에 돌기 때문에
(예: 미국 12/10(목) 장 → KST 12/11(금) 04:30) 파일 이름의 날짜는 KST 날짜가 아니라 **미국 동부 날짜**다. 롤백은 `config.yaml` 의 `analysis.source: api` (고정 watchlist + TradingAgents 컨테이너).

## 분석 대상 (file 모드, config watchlist 대신)
**그날 분석 대상 = 보유 종목 전부 + 봇이 고른 비보유(회전) 종목.**
- 보유 종목: `data/holdings/latest.json` 의 `tickers` (orchestrator 가 매일 매매 후 갱신, 처음엔 `scripts/dump_holdings.py`).
  orchestrator 는 실행 시점의 실제 Toss 보유 목록을 기준으로 검사한다.
- 비보유 종목: `universe.txt`(`analysis.universe_file`, 기본 Nasdaq-100 ∪ S&P 500, 약 518개) 안에서만 고른다.
- 비보유 종목 수 ≤ `analysis.rotating_slots`(기본 설정 3, 미설정이면 max(3, watchlist 수 − 보유 수)).
- **회전 규칙:** 최근 `analysis.recent_days`(기본 5, 달력일) 안의 신호 파일에 나온 비보유 종목은 다시 고르지 않는다.
  매일 다른 종목을 보기 위한 규칙이고, 어겨도 주문은 막지 않고 경고만 남는다.

## 봇의 매일 절차 — 오전 세션 (KST 22:30 전에 끝낼 것, 저장소 루트 `<repo>` 에서)
1. `<repo>\venv\Scripts\python.exe scripts\dump_market_data.py --candidates`
   → `data/market/<date>-candidates.json`: `held`, `rotating_slots`, `recently_analyzed`, 보유+universe 전 종목의 종가·지표 요약, 레짐.
2. `held` 는 전부 포함. universe 에서 `recently_analyzed` 를 뺀 종목 중 `rotating_slots` 개 이하를 고른다.
3. `<repo>\venv\Scripts\python.exe scripts\dump_market_data.py <보유 티커들> <고른 티커들>`
   → `data/market/<date>.json`: OHLCV 30일, SMA20/50/200, RSI14, MACD, 52주 고저, 뉴스 헤드라인, 레짐.
4. 판단 후 `data/signals/<date>.json.tmp` 에 쓰고 `data/signals/<date>.json` 으로 rename.

`<date>` 는 실행 호스트의 한국 날짜 = 그날 밤 열리는 미국 거래일. 늦으면 그날 매매 0건 + 텔레그램 경고.

## 봇 절차 — 마감 전 세션 (`close`, KST 04:30 전에 끝낼 것)
미국 정규장 중(09:30 ET 이후)에 시작한다. 권장 시작: **KST 03:30**(= 13:30 EST).
서머타임(EDT) 땐 KST 04:30 트리거가 15:30 ET 라 14:45 ET 매매에 늦다 — 트리거를 KST 03:30 으로, 봇 시작을 KST 02:30 으로 당겨야 한다. 저장소 루트에서:
1. `data/holdings/latest.json` 의 `as_of` 가 그날 오전 매매(09:31 ET) 이후인지 확인 — orchestrator 가 오전 세션
   매매 직후 갱신한다. 오래됐으면 `<repo>\venv\Scripts\python.exe scripts\dump_holdings.py`.
2. `<repo>\venv\Scripts\python.exe scripts\dump_market_data.py --candidates --intraday`
   → `data/market/<date>-close-candidates.json`: 오전 후보 파일과 같고, 종목마다 `intraday`
   (`price` 현재가, `prev_close`, `change_pct` 장중 변동률 %, `volume` 당일 누적 거래량)가 붙는다.
3. 보유 종목 전부 + 비보유 `rotating_slots` 개 이하를 고른다 (회전 규칙은 이전 날짜의 두 세션 파일 기준,
   같은 날 오전 파일의 종목은 다시 골라도 된다).
4. `<repo>\venv\Scripts\python.exe scripts\dump_market_data.py --intraday <보유 티커들> <고른 티커들>`
   → `data/market/<date>-close.json`: 오전 상세 파일 + 종목마다 `intraday`.
   장중엔 일봉 마지막 행이 진행 중인 당일 봉이라 `ohlcv`/지표도 현재가 기준이다.
5. 판단 후 `data/signals/<date>-close.json.tmp` 에 쓰고 `data/signals/<date>-close.json` 으로 rename.
   `"session": "close"` 필수.

`--intraday` 의 `--date` 기본값은 미국 동부 날짜다 (KST 새벽에 돌려도 그날 미국 거래일).

### 마감 전 세션 규칙 (orchestrator)
- `python -m orchestrator.main --session close` (`<repo>\scripts\run_daily.ps1 -Session close`). file 모드 전용.
- 시작 시 토스 장 운영 정보(`/market-calendar/US`)에서 지금 열려 있는 정규장(KST 새벽에는 `today` 가 아니라
  `previousBusinessDay`) 시간 안이고 `cutoff_et`(14:55 ET)·
  정규장 끝 60분 전(반일장 13:00 ET 마감이면 12:00) 중 이른 시각 전이어야 한다. 토스가 미국 주식 금액 주문(매수)을
  정규장 종료 1시간 전까지만 받기 때문이다(422 `amount-order-outside-regular-hours`). 매도도 같은 기준을 쓴다. 아니면(휴장·반일장·지각) 세션을 건너뛰고 이유를 알림과 로그에 남긴다.
  14:45 ET 까지 기다린 뒤, 주문 직전에 한 번 더 확인해 지났으면 주문 없이 끝낸다 (장 마감 뒤 주문이 다음 날로 넘어가지 않게).
- 중복 방지는 세션 단위: DB 키·clientOrderId·알림 태그가 `<date>-close`. 오전 세션 완료/주문 기록이
  마감 전 세션을 막지 않고, 같은 세션 재실행만 막힌다.
- **오전에 주문이 나간 종목은 마감 전 세션에서 매수/매도 안 함** (`block_tickers_traded_in_open: true`, 기본).
  오전 매수 종목의 재매수(과매수)와 당일 매수 후 매도(왕복 수수료·환전)를 막는다. 거부 사유 `traded_in_open_session`.
  끄더라도 기존 리스크 로직(종목당 총자산 `max_position_pct`, USD 현금 x `buy_cash_ratio`)은 그대로 적용된다.
- 레짐 판정·스위치는 오전 세션만 한다. 레짐이 `risk_off` 면 마감 전 세션은 롱 매매를 건너뛴다.
- 매매 후 `data/holdings/latest.json` 을 다시 갱신한다 (다음날 오전 세션용).

## 스키마 (v1)
```json
{
  "schema_version": 1,
  "run_date": "2026-12-09",
  "generated_at": "2026-12-09T12:50:00Z",
  "valid_until": "2026-12-09T16:00:00Z",
  "generator": "orca-trading-bot",
  "session": "open",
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
- `session`: `"open"`(생략 가능) 또는 `"close"`(마감 전 파일에 필수). 파일 경로의 세션과 다르면 거부.

## rating ↔ action (불일치면 그 종목 거부)
| rating | action | BUY 배분 가중치 |
|---|---|---|
| Buy | BUY | 2 |
| Overweight | BUY | 1 |
| Hold | HOLD | – |
| Underweight | SELL | – |
| Sell | SELL | – |

## valid_until / generated_at
| 세션 | `valid_until` 권장 | `generated_at` 조건 |
|---|---|---|
| open | 09:31 ET 직후: EST `<run_date>T14:45:00Z`, EDT `<run_date>T13:45:00Z` | 검증 시점 기준 12시간 이내 |
| close | 14:45 ET 직후: EST `<run_date>T19:50:00Z`, EDT `<run_date>T18:50:00Z` | `<run_date>` 09:30 ET 이후(장중 데이터) + 검증 시점 기준 3시간 이내 |

파일 검증은 세션 시작(트리거) 직후 한 번만 한다.

## 검증 결과
**파일 전체 거부 (그 세션 매매 없음 + 텔레그램 경고):** 파일 없음 · JSON 파싱 실패 · `schema_version` ≠ 1 ·
`run_date` ≠ 오늘(미국 거래일) · `session` 불일치 · 현재 > `valid_until` · `generated_at` 이 오래됨(open 12시간,
close 3시간) 또는 (close) 09:30 ET 이전 · `signals` 가 리스트 아님 ·
비보유 종목 수 > `rotating_slots` · universe 파일을 못 읽음.

**그 종목만 제외 (경고):** `action`/`rating` 이 enum 밖 · rating/action 모순 · 같은 티커 중복 ·
비보유 종목이 universe 밖.

**보유 종목이 빠지거나 제외되면:** HOLD 처리 + 경고 (매도 판단 누락을 알리기 위해).

**경고만:** 최근 `recent_days` 안에 분석한 비보유 종목 재선정.

매 읽기마다 파일 sha256 이 로그(`[signal-file]`)에 남는다.
