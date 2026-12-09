"""파일 기반 분석 신호 (config analysis.source: file).

외부(Orca 트레이딩 봇)가 data/signals/<YYYY-MM-DD>.json 을 쓰고, orchestrator 는
load_day_signals 로 그날 분석 대상과 종목별 (action, reasoning, raw_decision) 를 얻는다.
분석 대상 = 보유 종목 전부 + 봇이 고른 비보유(회전) 종목. 스키마/규칙: docs/signals-schema.md

- 파일 단위 문제(없음/깨짐/stale/스키마/회전 종목 수 초과) -> SignalFileError, 그날 매매 없음.
- 종목 단위 문제(enum 밖, 모순, 중복, universe 밖) -> 그 종목만 제외하고 경고.
- 보유 종목이 빠지면 HOLD + 경고. 최근 분석한 비보유 종목 재선정은 경고만.
"""

import hashlib
import json
import os
from datetime import date, datetime, timedelta, timezone

from orchestrator.decision_mapping import normalize_decision

SCHEMA_VERSION = 1
SIGNALS_DIR = os.path.join("data", "signals")
HOLDINGS_PATH = os.path.join("data", "holdings", "latest.json")
MAX_AGE = timedelta(hours=12)
ACTIONS = {"BUY", "SELL", "HOLD"}
RATINGS = {"buy", "overweight", "hold", "underweight", "sell"}
MISSING_HELD = ("HOLD", "신호 누락 -- 보유 유지(HOLD)", "Hold")


class SignalFileError(Exception):
    """신호 파일이 없거나, 깨졌거나, 오래됐거나, 스키마에 맞지 않는다."""


def held_symbols(holdings_items):
    """Toss get_holdings() items -> 수량 > 0 인 티커 목록 (수량/금액은 버린다)."""
    return sorted(h["symbol"] for h in holdings_items if float(h.get("quantity") or 0) > 0)


def write_holdings(symbols, path=HOLDINGS_PATH, now=None):
    """봇이 읽을 보유 티커 목록만 쓴다 -- 수량/금액/계좌 정보는 넣지 않는다."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    doc = {"as_of": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
           "tickers": sorted(symbols)}
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
    os.replace(path + ".tmp", path)
    return path


def read_universe(path):
    with open(path, encoding="utf-8") as f:
        return {line.split("#")[0].strip() for line in f} - {""}


def recent_tickers(run_date, days, signals_dir=SIGNALS_DIR):
    """run_date 이전 days 일(달력일)의 신호 파일에 나온 티커 집합. 깨진 파일은 무시."""
    d0 = date.fromisoformat(run_date)
    out = set()
    for i in range(1, days + 1):
        path = os.path.join(signals_dir, f"{d0 - timedelta(days=i)}.json")
        try:
            with open(path, encoding="utf-8") as f:
                out |= {s["ticker"] for s in json.load(f)["signals"]}
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return out


def _parse_ts(value, field):
    try:
        ts = datetime.fromisoformat(str(value))
    except ValueError:
        raise SignalFileError(f"{field} 형식 오류: {value!r}") from None
    if ts.tzinfo is None:
        raise SignalFileError(f"{field} 에 시간대가 없습니다: {value!r}")
    return ts


def _load_doc(run_date, signals_dir, now):
    path = os.path.join(signals_dir, f"{run_date}.json")
    try:
        with open(path, "rb") as f:
            blob = f.read()
    except FileNotFoundError:
        raise SignalFileError(f"신호 파일 없음: {path}") from None
    print(f"[signal-file] {path} sha256={hashlib.sha256(blob).hexdigest()}", flush=True)
    try:
        doc = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SignalFileError(f"신호 파일 파싱 실패: {exc}") from None
    if not isinstance(doc, dict):
        raise SignalFileError("신호 파일 최상위가 객체가 아닙니다")
    if doc.get("schema_version") != SCHEMA_VERSION:
        raise SignalFileError(f"schema_version 불일치: {doc.get('schema_version')!r} (기대 {SCHEMA_VERSION})")
    if doc.get("run_date") != run_date:
        raise SignalFileError(f"run_date 불일치: {doc.get('run_date')!r} (오늘 {run_date})")
    if now > _parse_ts(doc.get("valid_until"), "valid_until"):
        raise SignalFileError(f"valid_until 지남: {doc.get('valid_until')}")
    if now - _parse_ts(doc.get("generated_at"), "generated_at") > MAX_AGE:
        raise SignalFileError(f"generated_at 이 {MAX_AGE} 보다 오래됨: {doc.get('generated_at')}")
    if not isinstance(doc.get("signals"), list):
        raise SignalFileError("signals 가 리스트가 아닙니다")
    return doc


def _parse_entry(ticker, sig):
    action = sig.get("action")
    rating = str(sig.get("rating", ""))
    if action not in ACTIONS:
        raise SignalFileError(f"{ticker} action 이 enum 밖: {action!r}")
    if rating.lower() not in RATINGS:
        raise SignalFileError(f"{ticker} rating 이 enum 밖: {rating!r}")
    if normalize_decision(rating) != action:
        raise SignalFileError(f"{ticker} rating {rating} 와 action {action} 가 모순")
    return action, str(sig.get("reasoning", "")), rating


def load_day_signals(run_date, held, universe, max_rotating, recent_days=5,
                     signals_dir=SIGNALS_DIR, now=None):
    """-> ({ticker: (action, reasoning, raw_decision)}, [경고 문자열]). 보유 종목이 먼저 온다."""
    doc = _load_doc(run_date, signals_dir, now or datetime.now(timezone.utc))
    held = set(held)
    by_ticker = {}
    warnings = []
    for sig in doc["signals"]:
        if isinstance(sig, dict) and isinstance(sig.get("ticker"), str):
            by_ticker.setdefault(sig["ticker"], []).append(sig)
        else:
            warnings.append(f"알 수 없는 signals 항목 무시: {str(sig)[:80]}")

    rotating = [t for t in by_ticker if t not in held]
    if len(rotating) > max_rotating:
        raise SignalFileError(f"비보유 종목 {len(rotating)}개가 상한 {max_rotating}개 초과: {rotating}")
    recent = recent_tickers(run_date, recent_days, signals_dir)

    parsed = {}
    for t, entries in by_ticker.items():
        if len(entries) > 1:
            warnings.append(f"{t} 신호가 {len(entries)}개 -- 모호하여 제외")
            continue
        if t not in held and t not in universe:
            warnings.append(f"{t} 는 보유 종목도 universe 종목도 아님 -- 제외")
            continue
        try:
            parsed[t] = _parse_entry(t, entries[0])
        except SignalFileError as exc:
            warnings.append(f"{exc} -- 제외")
            continue
        if t not in held and t in recent:
            warnings.append(f"{t} 는 최근 {recent_days}일 안에 분석한 비보유 종목 (회전 규칙 위반, 주문은 진행)")

    result = {}
    for t in sorted(held):
        if t not in parsed:
            warnings.append(f"보유 종목 {t} 신호 없음 -- HOLD 처리")
        result[t] = parsed.get(t, MISSING_HELD)
    result.update((t, v) for t, v in parsed.items() if t not in held)
    return result, warnings
