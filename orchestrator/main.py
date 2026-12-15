import argparse
import os
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from orchestrator.config import load_config
from orchestrator.notifier import (
    ping_healthcheck,
    send_telegram_message,
    wait_for_telegram_reply,
)
from orchestrator import regime as regime_module
from orchestrator.risk_engine import AccountState, Decision, RiskDecision, evaluate_decisions
from orchestrator.signal_file import (
    SESSION_SUFFIX,
    SignalFileError,
    held_symbols,
    load_day_signals,
    read_universe,
    write_holdings,
)
from orchestrator.state import (
    count_consecutive_signal,
    get_current_regime,
    has_order_been_placed,
    has_run_completed_today,
    init_db,
    mark_order_placed_with_retry,
    mark_run_completed,
    mark_run_started,
    placed_tickers,
    record_holdings,
    record_order,
    record_regime_signal,
)
from orchestrator.toss_client import TossApiError, TossClient, daily_pnl_pct_by_ticker
from orchestrator.trading_agents_client import (
    FallbackExhaustedError,
    QuotaExhaustedError,
    run_analysis,
)

STOP_FILE = "STOP"
DB_PATH = "data/trading.db"
SELL_SETTLE_SECONDS = 10
ET = ZoneInfo("America/New_York")
# 마감 전 세션: 정규장 끝(반일장 포함) 이 시간 전까지만 주문. 토스는 금액 주문(매수)을 장 끝 1시간 전까지만
# 받는다(422 amount-order-outside-regular-hours). 매도(수량 주문)는 더 늦게 가능하지만 세션 전체를 한 기준으로 둔다.
CLOSE_MARGIN = timedelta(minutes=60)
# TradingAgents 5단계 등급 중 BUY 로 매핑되는 것들의 배분 가중치 (그 외는 1)
BUY_WEIGHTS = {"buy": 2.0, "overweight": 1.0}


def _et_today_at(now, hhmm):
    hour, minute = map(int, hhmm.split(":"))
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _wait_until_trade_time(trade_time_et):
    """분석이 일찍 끝났으면 trade_time_et(미국 동부 HH:MM)까지 기다린다. 이미 지났으면 바로 진행.
    ZoneInfo 로 계산하므로 EST/EDT 전환을 따라간다."""
    if not trade_time_et:
        return
    now = datetime.now(ET)
    delay = (_et_today_at(now, trade_time_et) - now).total_seconds()
    if 0 < delay < 8 * 3600:
        time.sleep(delay)


def _close_window_problem(toss, config):
    """마감 전 세션: 지금이 토스 정규장 시간 안이고, close_cutoff_et 와 장 끝-60분 중 이른 시각 전이면 None.
    휴장일·반일장(13:00 ET 마감)·지각 실행이면 판단에 쓴 시간을 담은 설명 -- 장 마감 뒤 주문이 다음 날로 넘어가는 것을 막는다."""
    window = toss.us_regular_market_window()
    now = datetime.now(ET)
    if window is None:
        return f"현재 {now:%Y-%m-%d %H:%M %Z}, 열리는 정규장 없음"
    if window[0] <= now < min(window[1] - CLOSE_MARGIN, _et_today_at(now, config.close_cutoff_et)):
        return None
    start, end = (t.astimezone(ET) for t in window)
    return (f"현재 {now:%Y-%m-%d %H:%M %Z}, 정규장 {start:%m-%d %H:%M}~{end:%m-%d %H:%M} ET, "
            f"주문 마감 {config.close_cutoff_et} ET 또는 장 끝 60분 전")


def _notify_skip(config, text):
    """세션을 건너뛰는 이유나 결과 요약을 로그(stdout)에 먼저, 그다음 텔레그램에 남긴다."""
    print(text, flush=True)
    send_telegram_message(config, text)


def _signal_file_plan(config, run_date, held, session="open"):
    """file 모드: (분석 대상 티커 목록, analyze 함수). 파일 거부면 대상 없음 + 경고."""
    slots = config.rotating_slots
    if slots is None:
        slots = max(3, len(config.watchlist) - len(held))
    tag = run_date + SESSION_SUFFIX[session]
    try:
        signals, warnings = load_day_signals(
            run_date, held, read_universe(config.universe_file), slots, config.recent_days,
            session=session,
        )
    except (SignalFileError, OSError) as exc:
        print(f"[signal-file] 거부: {exc}", flush=True)
        send_telegram_message(config, f"[{tag}] 신호 파일 거부 -- 이번 세션 매매 없음: {exc}")
        return [], None
    if warnings:
        print("[signal-file] " + " | ".join(warnings), flush=True)
        send_telegram_message(
            config, f"[{tag}] 신호 파일 경고\n" + "\n".join(f"- {w}" for w in warnings)
        )
    return list(signals), lambda ticker, _run_date: signals[ticker]


def _process_order(conn, toss, run_date, r, execute, summary_lines):
    """RiskDecision 하나를 기록하고 (execute 면) 주문한다. 실제 주문이 나갔으면 True."""
    record_order(conn, run_date, r.ticker, r.action, r.amount_usd, r.approved, r.reason)
    amount = f" ${r.amount_usd:,.2f}" if r.action == "BUY" and r.approved else ""
    summary_lines.append(
        f"- {r.ticker} {r.action}{amount}: {'승인' if r.approved else '거부'} ({r.reason})"
    )
    if r.reasoning:
        summary_lines.append(f"  이유: {r.reasoning}")

    if not r.approved or not execute:
        return False

    if has_order_been_placed(conn, run_date, r.ticker, r.action):
        summary_lines.append("  이미 주문 처리됨 - 재실행에서 건너뜀")
        return False

    client_order_id = f"{run_date}-{r.ticker}-{r.action}"
    result = None
    sold_quantity = None
    try:
        if r.action == "BUY":
            result = toss.place_market_buy(r.ticker, r.amount_usd, client_order_id)
        elif r.action == "SELL":
            sold_quantity = toss.get_holding_quantity(r.ticker)
            if float(sold_quantity) > 0:
                result = toss.place_market_sell(r.ticker, sold_quantity, client_order_id)
    except TossApiError as exc:
        # Order was never confirmed placed. Isolated to this ticker so
        # one rejected/failed order (e.g. insufficient funds, invalid
        # symbol) doesn't block the remaining tickers' orders.
        summary_lines.append(f"  주문 실패 (토스 API 오류): {exc}")
        return False
    except Exception as exc:
        summary_lines.append(f"  주문 실패: {exc}")
        return False

    if result is None:
        return False
    summary_lines.append(f"  주문 접수 (주문번호 {result.get('orderId')})")

    try:
        mark_order_placed_with_retry(
            conn, run_date, r.ticker, r.action, result["orderId"],
            quantity=sold_quantity if r.action == "SELL" else None,
        )
    except Exception as exc:
        # Order WAS placed (real money moved) but the local ledger
        # write failed — must be visually distinct from a normal
        # rejection/failure since same-day retry won't happen
        # (mark_run_completed still fires below).
        summary_lines.append(
            f"[{run_date}] {r.ticker} 주문은 체결됐으나 로컬 기록 실패 "
            f"(order_id={result['orderId']}): {exc} - 수동 확인 필요"
        )
    return True


def _handle_regime(conn, toss, config, run_date, account, dry_run):
    """8.5단계: 레짐 판정 + 스위치.

    반환: True 이면 이 실행은 레짐 스위치로 완결됨 (롱 분석/주문 단계를 건너뜀).
          False 이면 호출부가 기존 롱 흐름을 계속 진행.
    """
    rs = config.regime_switch
    prev_regime, pending = get_current_regime(conn)

    data = regime_module.fetch_regime_data(rs.proxy_ticker, rs.sma_long, rs.sma_short)

    if data is None:
        new_regime, transitioned = prev_regime, False
        lines = [f"[{run_date}] 레짐 판정 스킵 (데이터 조회 실패) — 이전 레짐({prev_regime}) 유지"]
    else:
        raw_off, raw_on = regime_module.compute_raw_signals(data, rs.vix_threshold)
        record_regime_signal(
            conn, run_date, raw_off, raw_on,
            data.qqq_close, data.sma200, data.sma50, data.vix,
        )
        off_streak = count_consecutive_signal(conn, run_date, "risk_off")
        on_streak = count_consecutive_signal(conn, run_date, "risk_on")
        new_regime, transitioned = regime_module.evaluate_regime(
            prev_regime, off_streak, on_streak, rs.confirm_days
        )
        vix_str = f"{data.vix:.1f}" if data.vix is not None else "N/A"
        head = f"[{run_date}] 레짐: {new_regime}"
        if transitioned:
            head += f" (전환: {prev_regime}→{new_regime})"
        lines = [head, f"  QQQ {data.qqq_close:.0f} / 200일선 {data.sma200:.0f} / VIX {vix_str}"]

    if new_regime == "risk_off":
        lines += regime_module.execute_switch_to_off(
            conn, toss, config, run_date, config.watchlist, account.positions_usd,
            dry_run, transitioned, pending,
        )
        send_telegram_message(config, "\n".join(lines))
        return True

    if transitioned:  # risk_off -> risk_on
        regime_module.execute_switch_to_on(conn, toss, config, run_date, dry_run, lines)
    if lines:
        send_telegram_message(config, "\n".join(lines))
    return False


def run(dry_run, session="open"):
    """session: open = 장 시작 직후(trade_time_et), close = 장 마감 전(close_trade_time_et).

    trade_date 는 두 세션 모두 같은 미국 거래일 -- open 은 KST 22:30 의 로컬 날짜(= 그날 ET 날짜),
    close 는 KST 로 다음날 새벽에 돌기 때문에 ET 날짜를 쓴다. run_date 는 세션 키
    ("YYYY-MM-DD" / "YYYY-MM-DD-close") 로 runs/orders/clientOrderId/알림에 쓰여, 두 세션이
    서로의 완료·주문 기록에 막히지 않고 같은 세션 재실행만 막힌다."""
    config = load_config()
    conn = None
    close = session == "close"
    trade_date = datetime.now(ET).date().isoformat() if close else date.today().isoformat()
    run_date = trade_date + SESSION_SUFFIX[session]

    try:
        db_dir = os.path.dirname(DB_PATH)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        conn = init_db(DB_PATH)

        if os.path.exists(STOP_FILE):
            _notify_skip(config, f"[{run_date}] STOP 파일 발견 - 자동매매를 건너뜁니다.")
            ping_healthcheck(config)
            return

        ping_healthcheck(config, "/start")

        if has_run_completed_today(conn, run_date):
            _notify_skip(config, f"[{run_date}] 오늘 실행이 이미 완료되어 재실행을 건너뜁니다.")
            ping_healthcheck(config)
            return

        mark_run_started(conn, run_date)

        toss = TossClient(config.toss_client_id, config.toss_client_secret)

        if close and config.analysis_source != "file":
            _notify_skip(config, f"[{run_date}] 마감 전 세션은 analysis.source: file 에서만 돈다 - 건너뜁니다.")
            ping_healthcheck(config)
            mark_run_completed(conn, run_date)
            return

        if close and (problem := _close_window_problem(toss, config)):
            _notify_skip(
                config,
                f"[{run_date}] 휴장일이거나 정규장 마감 전 주문 가능 시간이 아님 - 마감 전 세션을 건너뜁니다. ({problem})",
            )
            ping_healthcheck(config)
            mark_run_completed(conn, run_date)
            return

        if not close and not toss.is_us_market_open_today():
            _notify_skip(config, f"[{run_date}] 오늘은 미국 증시 휴장일 - 분석/주문을 건너뜁니다.")
            ping_healthcheck(config)
            mark_run_completed(conn, run_date)
            return

        account = toss.get_account_state(config.watchlist)
        start_holdings = toss.get_holdings()
        record_holdings(conn, run_date, start_holdings)

        if config.regime_switch.enabled and close:
            # 레짐 판정/스위치는 하루 한 번(오전 세션)만 -- 신호 연속일수가 두 번 세지지 않게.
            if get_current_regime(conn)[0] == "risk_off":
                _notify_skip(config, f"[{run_date}] 레짐 risk_off - 마감 전 롱 매매를 건너뜁니다.")
                ping_healthcheck(config)
                mark_run_completed(conn, run_date)
                return
        elif config.regime_switch.enabled:
            if _handle_regime(conn, toss, config, run_date, account, dry_run):
                ping_healthcheck(config)
                if not dry_run:
                    mark_run_completed(conn, run_date)
                return

        if config.analysis_source == "api":
            tickers, analyze = config.watchlist, run_analysis
        else:
            tickers, analyze = _signal_file_plan(
                config, trade_date, held_symbols(start_holdings), session
            )
        decisions = []
        for ticker in tickers:
            try:
                action, reasoning, raw_decision = analyze(ticker, run_date)
            except FallbackExhaustedError as exc:
                send_telegram_message(config, f"[{run_date}] {ticker} 분석 실패 — {exc}")
                continue
            except QuotaExhaustedError:
                send_telegram_message(
                    config,
                    f"[{run_date}] {ticker} 분석 실패 — Gemini 일일 요청 한도 초과 (내일 자동 리셋됨)",
                )
                continue
            except Exception as exc:
                send_telegram_message(config, f"[{run_date}] {ticker} 분석 실패: {exc}")
                continue
            decisions.append(
                Decision(
                    ticker=ticker, action=action, reasoning=reasoning,
                    weight=BUY_WEIGHTS.get(str(raw_decision).strip().lower(), 1.0),
                )
            )

        # 분석은 장 시작 전에 미리 돌리고, 매매는 trade_time_et(장 시작 직후)에 한다.
        _wait_until_trade_time(
            getattr(config, "close_trade_time_et" if close else "trade_time_et", "")
        )
        # 장 시작 후 종목별 당일 손익률로 서킷브레이커를 판단 (evaluate_decisions)
        account = toss.get_account_state(tickers)

        # 마감 전 세션: 오전에 주문이 나간 종목은 다시 사거나(과매수) 되팔지(당일 왕복) 않는다.
        blocked = []
        if close and config.close_block_open_traded:
            traded = placed_tickers(conn, trade_date)
            blocked = [
                RiskDecision(d.ticker, d.action, 0.0, False, "traded_in_open_session", d.reasoning)
                for d in decisions if d.action != "HOLD" and d.ticker in traded
            ]
            decisions = [d for d in decisions if d.action == "HOLD" or d.ticker not in traded]

        # 매도를 먼저 내고, 그 뒤 USD 현금으로 매수를 배분한다 (매도 대금도 매수에 쓰기 위해).
        sell_side = [d for d in decisions if d.action != "BUY"]
        buy_side = [d for d in decisions if d.action == "BUY"]
        sell_results = blocked + evaluate_decisions(sell_side, account, config.risk_limits)

        approval_granted = True
        if not dry_run and config.approval_enabled and (
            buy_side or any(r.approved for r in sell_results)
        ):
            proposal_lines = [f"[{run_date}] 제안 주문 (승인 대기)"]
            for r in sell_results:
                if r.approved:
                    proposal_lines.append(f"- {r.ticker} {r.action}")
                    if r.reasoning:
                        proposal_lines.append(f"  이유: {r.reasoning}")
            for d in buy_side:
                proposal_lines.append(f"- {d.ticker} BUY (가중치 {d.weight:g}, 금액은 매도 후 USD 현금으로 배분)")
                if d.reasoning:
                    proposal_lines.append(f"  이유: {d.reasoning}")
            proposal_lines.append(
                f"{config.approval_timeout_minutes}분 안에 '승인' 또는 '거부'로 답장해주세요. "
                "무응답 시 자동 거부됩니다."
            )
            send_telegram_message(config, "\n".join(proposal_lines))

            reply = wait_for_telegram_reply(
                config, timeout_seconds=config.approval_timeout_minutes * 60
            )
            approval_granted = reply == "approved"
            send_telegram_message(
                config,
                f"[{run_date}] 승인 결과: {reply} — "
                + ("주문을 실행합니다." if approval_granted else "주문 없이 종료합니다."),
            )

        summary_lines = [f"[{run_date}] 자동매매 결과{' (드라이런)' if dry_run else ''}"]
        execute = not dry_run and approval_granted
        if close and execute and (problem := _close_window_problem(toss, config)):
            summary_lines.append(f"장 마감이 임박해(또는 정규장 밖) 주문 없이 종료 ({problem})")
            print(f"[{run_date}] {summary_lines[-1]}", flush=True)
            execute = False
        sells_placed = [_process_order(conn, toss, run_date, r, execute, summary_lines) for r in sell_results]

        if buy_side:
            if any(sells_placed):
                time.sleep(SELL_SETTLE_SECONDS)  # 시장가 매도 체결/매수가능금액 반영 대기
            holdings = toss.get_holdings()
            cash_usd = toss.get_purchasing_power_usd()
            buy_account = AccountState(
                positions_usd={h["symbol"]: float(h["marketValue"]["amount"]) for h in holdings},
                daily_pnl_pct=account.daily_pnl_pct,
                cash_usd=cash_usd,
                daily_pnl_pct_by_ticker=daily_pnl_pct_by_ticker(holdings),
            )
            equity = sum(buy_account.positions_usd.values()) + cash_usd
            summary_lines.append(
                f"매수 배분: USD 현금 ${cash_usd:,.2f} x {config.risk_limits.buy_cash_ratio:.0%}"
                f" / 종목당 상한 ${equity * config.risk_limits.max_position_pct / 100:,.2f}"
                f" (총자산 ${equity:,.2f}의 {config.risk_limits.max_position_pct:g}%)"
            )
            for r in evaluate_decisions(buy_side, buy_account, config.risk_limits):
                _process_order(conn, toss, run_date, r, execute, summary_lines)

        _notify_skip(config, "\n".join(summary_lines))
        try:  # 봇이 다음 날 분석 대상을 정할 때 읽는다 (티커만)
            write_holdings(held_symbols(toss.get_holdings()))
        except Exception as exc:
            send_telegram_message(config, f"[{run_date}] 보유 종목 파일 저장 실패: {exc}")
        ping_healthcheck(config)
        if approval_granted:
            mark_run_completed(conn, run_date)
        else:
            send_telegram_message(
                config,
                f"[{run_date}] 승인되지 않아 오늘 다시 실행하면 재승인을 받을 수 있습니다.",
            )

    except Exception as exc:
        send_telegram_message(config, f"[{run_date}] 실행 중 예외 발생: {exc}")
        ping_healthcheck(config, "/fail")
        raise
    finally:
        if conn:
            conn.close()


def main():
    # 로그로 리다이렉트되면 stdout 이 cp949 라서, cp949 에 없는 문자(이모지 등)를
    # print 하면 UnicodeEncodeError 로 주문 전에 죽을 수 있다 -> '?' 로 바꿔 출력.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--session", choices=["open", "close"], default="open",
                        help="open: 장 시작 직후 매매(기본), close: 장 마감 전 매매")
    args = parser.parse_args()
    run(dry_run=args.dry_run, session=args.session)


if __name__ == "__main__":
    main()
