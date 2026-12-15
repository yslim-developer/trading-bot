# 주식 분석 자동매매 봇 (Phase 1)

TradingAgents(docker) 분석 결과를 토스증권 오픈API로 완전자동 실행하는 봇. 상세 설계는
`docs/superpowers/specs/2026-08-21-trading-bot-design.md` 참고.

## 전체 실행 시퀀스

`orchestrator/main.py`의 `run()`이 매 실행마다(평일 22:40 스케줄 또는 수동 실행) 아래 순서로 동작한다.
각 단계는 조기 종료 지점을 갖고 있으며, 종료 시점과 무관하게 헬스체크 핑은 항상 나간다(`/start`는 STOP
체크 통과 직후, 성공은 각 종료 지점마다, 실패는 처리되지 않은 예외 발생 시).

```
1. data/ 디렉터리 생성 + SQLite 연결
2. STOP 파일 존재? ──yes──▶ 건너뜀 알림 + 헬스체크(성공) 핑 → 종료 (mark_run_started 전이라 기록 안 남음)
   │no
   ▼
3. 헬스체크(/start) 핑
4. 오늘 이미 완료됨? ──yes──▶ 건너뜀 알림 + 헬스체크(성공) 핑 → 종료
   │no
   ▼
5. mark_run_started 기록
6. 토스 API: 오늘 미국 정규장이 열리는지 확인 (휴장일이면 분석/주문 자체를 안 함)
   ──휴장──▶ 알림 + 헬스체크(성공) 핑 + mark_run_completed → 종료
   │개장
   ▼
7. 토스 API: 계좌 상태(보유종목/당일손익) 조회
8. (계좌 전체 손익 서킷브레이커는 없음 -- 11단계에서 종목별로 판단)
9. 분석 후 trade_time_et(09:31 ET)까지 대기 → 계좌 재조회
   │no
   ▼
10. 종목별 TradingAgents 분석 (종목 하나 실패해도 나머지는 계속)
    ├─ Gemini 일일 한도 초과 → ANTHROPIC_API_KEY/GROQ_API_KEY 설정 시 Claude → groq 순으로 자동 폴백해 재시도, 그래도 없으면
      구분된 알림 + 해당 종목만 스킵
    └─ 그 외 실패 → 일반 알림, 해당 종목만 스킵
11. 리스크 엔진 평가 (종목별 서킷브레이커: 보유 종목의 당일 손익률 <= daily_loss_circuit_pct(-3%)면 그 종목의
    매수/매도 모두 중단, 다른 종목은 정상 진행 / 최대 보유종목수 반영). 주문은 매도 먼저 → 매도 후 USD(외화) 현금을
    다시 조회 → 현금 x buy_cash_ratio(95%)를 BUY 종목에 가중 배분(Buy 2 : Overweight 1), 종목당 보유액은
    총자산(보유 주식 + USD 현금)의 max_position_pct(40%) 이하. 원화는 쓰지 않는다.
12. [승인모드 켜짐 + 드라이런 아님 + 승인된 주문 있음] ──yes──▶ 제안 주문 텔레그램 전송 →
    최대 timeout_minutes 동안 "승인"/"거부" 답장 대기 → 결과 알림
    │(승인모드 꺼짐이거나 드라이런이거나 승인된 주문 없음)
    ▼
13. 종목별로: 판단 근거 기록(record_order) → 알림 라인 추가 (TradingAgents의 Executive Summary가 있으면
    "이유:" 줄로 같이 표시)
    ├─ 거부/드라이런/미승인 → 주문 스킵(기록은 남음. 미승인/타임아웃이면 완료 처리도 안 해서 당일 재시도 가능)
    ├─ 이미 주문 처리됨(재시도 감지) → 스킵 + 안내
    ├─ 토스 API 오류/그 외 주문 실패 → 해당 건만 스킵하고 다음 종목 계속 진행
    └─ 주문 성공 → mark_order_placed 기록 (최대 3회 재시도. 그래도 실패하면 "체결됐으나 로컬 기록 실패" 별도 알림)
14. 전체 요약 텔레그램 전송 + 헬스체크(성공) 핑
    ├─ 승인 거부/타임아웃 → mark_run_completed 생략 (당일 재실행 시 재승인 가능)
    └─ 그 외 → mark_run_completed
   ※ 위 어디서든 처리되지 않은 예외 발생 시: 예외 알림 + 헬스체크(/fail) 핑 후 재발생(raise) → 프로세스
     비정상 종료로 Task Scheduler에 실패로 기록됨
```

## 최초 설정

1. ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
2. `git submodule update --init --recursive` (TradingAgents 코드 받기)
3. `cp .env.example .env` 후 값 채우기:
   - `TOSS_CLIENT_ID`, `TOSS_CLIENT_SECRET`: 토스증권 오픈API 발급 값
   - `GOOGLE_API_KEY`: Gemini 무료 API 키 (TradingAgents 컨테이너가 사용)
   - `ANTHROPIC_API_KEY` (선택, 유료): 아래 "LLM 폴백" 참고
   - `GROQ_API_KEY` (선택): 아래 "LLM 폴백" 참고
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`: 알림용 텔레그램 봇
   - `HEALTHCHECK_PING_URL` (선택): 아래 "무응답 감지" 참고
4. `config.yaml`에서 감시 종목·리스크 한도 확인/조정
5. `docker compose build` 로 TradingAgents 이미지 빌드

## 드라이런 (실주문 전 필수 검증)

```
python -m orchestrator.main --dry-run
```

며칠간 텔레그램 알림으로 "이런 주문이 나갔을 것"을 확인한 뒤에만 실거래로 전환할 것.

## 실거래 시작

```
python -m orchestrator.main
```

## 마감 전 2차 세션 (`--session close`)

오전 세션(KST 22:30 트리거, 09:31 ET 매매)과 별도로, 장 마감 전 14:45 ET(KST 04:45 EST / 03:45 EDT)에 한 번 더
매매한다 (토스는 미국 주식 금액 주문을 정규장 종료 1시간 전까지만 받는다). 신호 파일은 `data/signals/<미국 거래일>-close.json`, 봇 절차·검증 규칙은 `docs/signals-schema.md`.
설정은 `config.yaml` 의 `schedule.close_session`. 실행:

```powershell
python -m orchestrator.main --session close --dry-run   # 처음 며칠은 드라이런
powershell -NoProfile -ExecutionPolicy Bypass -File <repo>\scripts\run_daily.ps1 -Session close
```

작업 스케줄러 등록 (화~토 KST 04:30 = 미국 월~금 14:30 EST, 절전 해제).
트리거는 KST 고정이라 DST 자동 조정이 없다: 서머타임(EDT) 땐 04:30 KST = 15:30 ET 로 14:45 ET 를 넘겨 세션을 건너뛰므로
`-At 03:30` 으로 당겨야 한다.

```powershell
$a = New-ScheduledTaskAction -Execute powershell.exe -Argument '-NoProfile -ExecutionPolicy Bypass -File <repo>\scripts\run_daily.ps1 -Session close'
$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Tuesday,Wednesday,Thursday,Friday,Saturday -At 04:30
$s = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskName 'TradingAgent-Close' -Action $a -Trigger $t -Settings $s
```

늦게 시작돼도(StartWhenAvailable) 정규장 마감 60분 전/`cutoff_et`(14:55 ET) 이후면 주문 없이 끝난다.

## 킬스위치

`<repo>\STOP` 파일을 만들면 다음 실행부터 즉시 분석·주문을 건너뛴다. 파일을 지우면 재개.

주의: 이미 체결된 주문이나 기존 보유 종목에는 영향이 없다 — 다음 실행부터의 신규 판단·주문만 막는다.

## 반자동 (승인) 모드

기본값은 완전자동이지만, `config.yaml`에서 켜면 리스크 엔진이 승인한 주문을 실제로 실행하기 전에 텔레그램
승인을 받는다:

```yaml
approval:
  enabled: true
  timeout_minutes: 20
```

동작 방식:
- 그날 승인된 주문이 하나라도 있으면, 실행 전 텔레그램으로 제안 주문 목록을 보내고 답장을 기다린다(드라이런
  중에는 대기하지 않는다 — 어차피 주문이 안 나가므로).
- `timeout_minutes` 안에 `"승인"`(또는 `approve`/`yes`/`y`)으로 답장하면 그대로 주문 실행, `"거부"`(또는
  `reject`/`no`/`n`)로 답장하거나 시간 안에 응답이 없으면 그날은 주문 없이 종료한다. 판단 근거 자체는 승인
  여부와 무관하게 항상 DB에 기록된다.
- 종목별 개별 승인이 아니라 그날 제안된 주문 전체를 한 번에 승인/거부한다.
- 폴링 시작 시점 이전에 쌓여 있던 오래된 텔레그램 메시지는 무시하므로, 어제 보낸 메시지가 오늘의 승인으로
  잘못 인식되지 않는다.
- 거부하거나 시간 안에 응답이 없으면 그날 실행이 "완료" 처리되지 않으므로, 같은 날 다시
  `python -m orchestrator.main`을 실행하면 재분석 후 다시 승인을 받을 수 있다.

## LLM 폴백 (Gemini 한도 초과 시 Claude → groq로 자동 전환)

Gemini 무료 티어는 하루 요청 한도가 있어(gemini-3.5-flash 기준 20회/일), 감시 종목이 늘어나면 일부 종목이
"Gemini 일일 한도 초과"로 스킵될 수 있다. `.env`에 `GROQ_API_KEY`를 채워두면, Gemini가 한도 초과로 실패한
종목만 자동으로 [groq](https://console.groq.com)의 무료 오픈웨이트 모델(`openai/gpt-oss-120b`/
`openai/gpt-oss-20b`)로 재시도한다.

- `ANTHROPIC_API_KEY`를 채우면 groq보다 먼저 Claude(`claude-sonnet-5-5` deep/quick 모두)로
  재시도한다. 유료 API라 폴백이 일어난 종목만큼 과금된다. Claude도 실패하면 groq(키가 있을 때)로 넘어간다.
- Gemini가 정상 응답하면 폴백 제공자는 전혀 호출되지 않는다 — 순수 폴백이다.
- `GROQ_API_KEY`가 비어 있으면 기존과 동일하게 동작한다(해당 종목 스킵 + 구분된 알림).
- groq 계정을 여러 개 만들어 Gemini 자체를 우회하는 방식은 하지 않는다 — Google 무료 티어 약관 위반 소지가
  있어, 대신 별도 제공자로 자연스럽게 넘어가는 방식을 택했다.
- `docker/run_analysis.py`의 `PROVIDER_MODELS`에서 provider/모델 조합을 바꿀 수 있다. 이 스크립트는
  이미지에 포함되므로(`docker/Dockerfile`) 수정 후 `docker compose build`가 필요하다
  (`scripts/run_daily.ps1`이 매 실행 전 자동으로 빌드한다).
- Gemini가 한도 초과(`RESOURCE_EXHAUSTED`)뿐 아니라 과부하(`503 UNAVAILABLE`)로 실패해도 폴백한다.

## 판단 근거 알림

BUY/SELL/HOLD 각 결정마다 TradingAgents Portfolio Manager의 Executive Summary(왜 그렇게 판단했는지 요약)를
텔레그램 알림에 같이 보낸다. `docker/run_analysis.py`가 `final_state["final_trade_decision"]` markdown에서
`**Executive Summary**` 섹션을 뽑아 JSON의 `reasoning` 필드로 전달하고, `main.py`가 각 종목 알림 라인 아래에
"  이유: ..."로 붙인다. 승인모드에서는 승인 대기 메시지에도 같이 표시된다. 요약을 못 찾으면(형식이 다른 경우)
원문 앞부분을 잘라서 대신 보여준다.

`build_config()`에서 `output_language: "Korean"`을 설정해서 이 요약(및 다른 리포트/디베이트 텍스트)이
한글로 나오도록 강제한다. Rating(BUY/SELL/HOLD 판정)은 구조화 출력(enum)이라 언어 설정과 무관하게 항상
영문 값으로 고정되므로 `normalize_decision` 파싱에는 영향 없다.

## 레짐 스위치 (인버스 ETF, 선택)

`config.yaml`의 `regime_switch.enabled: true`로 켜면, 매 실행 시 시장 레짐을 규칙으로
판정해 하락장이면 롱을 전량 인버스 ETF로 전환한다. LLM(TradingAgents)은 쓰지 않는다.
기본값은 `false`라 켜기 전에는 기존 동작과 완전히 동일하다.

**판정 규칙 (QQQ를 지수 프록시로):**
- **risk-off 진입**: QQQ 종가 < 200일 SMA **그리고** (50일<200일 데드크로스 **또는**
  VIX > `vix_threshold`), `confirm_days`일 연속 충족
- **risk-on 복귀**: QQQ 종가 ≥ 200일 SMA, `confirm_days`일 연속 (진입보다 느슨 =
  휩쏘 완화)

**전환 동작:**
- risk_on → risk_off: watchlist 롱 전량 시장가 매도 → 매도대금·매수가능금액 중 작은 값의
  `max_deploy_pct`%로 `inverse_ticker`(기본 PSQ) 매수. 그 실행에서는 TradingAgents
  분석/주문을 건너뛴다(Gemini 호출 0). 서킷브레이커가 발동한 날도 스위치는 실행한다
  (레짐 신호는 2일 확인이라 하루 -3%로는 안 뒤집힘).
- 미국장 결제 지연으로 인버스 매수가 당일 불가하면, 매도만 하고 다음 실행에서 자동
  재시도한다(`regime_state.pending_inverse_buy`).
- risk_off → risk_on: 인버스 ETF 전량 매도 후 기존 롱 흐름 재개(이전 포트폴리오는
  복원하지 않음 — TradingAgents가 새로 구성).

**시세 데이터**: yfinance로 QQQ 일봉 + ^VIX를 받는다. 조회 실패 시 이전 레짐을 유지한다
(fail-safe). 이전이 risk_on이면 롱 흐름 정상 진행, 이미 risk_off면 방어 태세를 유지한다
(데이터가 없다고 롱을 다시 사지 않는다).

**드라이런**: 실제 주문·상태 변경을 하지 않고 알림만 보낸다. 드라이런 중에는 전이가 매일
재감지되어 알림이 반복되는 것이 정상이다.

**백테스트**: `python scripts/backtest_regime_switch.py`로 규칙 기본값을 검증한다.
2015~2026 구간 실측에서 휩쏘는 잘 억제되지만(전이 18회 중 7일내 재전환 1회) 강세장이 길어
바이앤홀드를 하회하고 최대낙폭 방어 효과도 제한적이다 — 실제로 켤 계획이면
`sma_long`/`confirm_days`/`vix_threshold`를 이 스크립트로 튜닝할 것.

**설정 (`config.yaml`):**

```yaml
regime_switch:
  enabled: false
  proxy_ticker: QQQ
  inverse_ticker: PSQ
  sma_long: 200
  sma_short: 50
  vix_threshold: 25.0
  confirm_days: 2
  max_deploy_pct: 90
```

## 리스크 엔진 백테스트 (개발용, 선택)

`scripts/backtest_risk_engine.py`는 서킷브레이커/포지션 캡이 실제 과거 시장 위기(2020 코로나 폭락, 2022
약세장)에서 어떻게 동작하는지 검증하는 오프라인 스크립트다. TradingAgents는 재호출하지 않는다(LLM 비용/속도
때문에 비현실적) — 대신 "매일 살 수 있으면 산다"는 최악의 탐욕적 매수 시그널로 안전장치 자체를 스트레스
테스트한다. 프로덕션 봇 실행에는 필요 없는 무거운 의존성(vectorbt, yfinance)을 따로 뺐다:

```
pip install -r requirements-backtest.txt
python scripts/backtest_risk_engine.py
```

**실측 결과 (오늘 config.yaml 기준)**: 2020 코로나 폭락 기간 서킷브레이커가 15회 발동했지만, 최악의 단일일
손익률(-15.29%, 2020-03-16, 실제 역사적 폭락일과 일치)은 막지 못했다 — 서킷브레이커는 그날 이미 발생한
손익을 보고 **추가 매수만 차단**하는 방식이라, 기존 보유분의 당일 손실 자체를 막는 스톱로스가 아니다. 한도를
늘릴 계획이면 이 특성을 알고 결정할 것.

## 로그

`scripts/run_daily.ps1`은 하루치 로그를 `logs/run-YYYY-MM-DD.log`로 남기고, 실행할 때마다 30일보다 오래된
로그 파일을 자동으로 정리한다.

## Windows 작업 스케줄러 등록 (평일 KST 22:40 실행)

미국 증시는 주말에 휴장이므로 토·일에는 트리거 자체가 실행되지 않도록 등록한다(스크립트 안에서 요일을 걸러내는
게 아니라, 스케줄러 트리거 단에서 막는다). PC가 예약 시각에 절전/꺼짐 상태일 수 있으므로 "놓친 시작을 최대한
빨리 실행" 옵션(`StartWhenAvailable`)을 반드시 켠다. `schtasks /create`는 이 옵션을 노출하지 않으므로
PowerShell로 등록한다:

```powershell
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-File <repo>\scripts\run_daily.ps1"
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 22:40
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable
Register-ScheduledTask -TaskName "TradingBot Daily Run" -Action $action -Trigger $trigger -Settings $settings -Force
```

미국 공휴일(추수감사절 등 증시 휴장일)은 요일 트리거로는 걸러지지 않지만, `main.py`가 매 실행 시 토스
오픈API의 `/api/v1/market-calendar/US`(해외 장 운영 정보)로 오늘 정규장이 열리는지 직접 확인한다. 휴장일이면
분석·주문 없이(Gemini 호출도 하지 않음) 알림과 로그에 이유를 남기고 종료한다.

**서머타임(DST) 자동 조정**: 위 등록 시각(22:40)은 미국 서머타임(EDT) 기준이다. `run_daily.ps1`은 매 실행
시작 시 .NET `TimeZoneInfo`로 오늘이 EDT인지 EST인지 확인해, 트리거 시각이 맞지 않으면(EDT면 22:40, EST면
23:40) 스스로 재등록한다 — 수동 조정이 필요 없다. 이 보정이 실패해도(예: 작업 스케줄러 접근 권한 문제) 그날
실행 자체는 막지 않고 계속 진행한다.

## 무응답 감지 (선택, 강력 권장)

봇 프로세스 안에서만 알림을 보내는 방식으로는 "PC가 예약 시각에 아예 깨어나지 않아 스크립트가 시작조차 못 한 경우"를
감지할 수 없다 — 프로세스가 없으면 알림을 보낼 주체도 없기 때문이다. 이를 잡으려면 PC 밖의 독립적인 감시 서비스가
필요하다.

1. [healthchecks.io](https://healthchecks.io)에 무료 가입 (신용카드 불필요)
2. Check를 하나 만들고, Period를 하루(24h)보다 넉넉하게(예: Grace Time 포함 26~27시간) 설정 — 예약 시각이 매일
   조금씩 밀릴 수 있는 여유를 둔다
3. 발급된 Ping URL을 `.env`의 `HEALTHCHECK_PING_URL`에 채워 넣는다
4. (선택) healthchecks.io의 Integrations에서 Telegram 연동을 추가하면, 놓친 체크인도 기존 텔레그램 채팅방으로
   알림이 온다

설정하면 봇이 실행 시작(`/start`), 정상 종료(성공), 처리되지 않은 예외로 실패(`/fail`) 시점마다 자동으로 핑을 보낸다.
`HEALTHCHECK_PING_URL`을 비워두면 이 기능은 조용히 비활성화된다(기존 동작에 영향 없음).
