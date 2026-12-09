"""파일 기반 분석 신호 리더 (config analysis.source: file).

외부(Orca 트레이딩 봇)가 data/signals/<YYYY-MM-DD>.json 을 쓰고, orchestrator 는
run_analysis 대신 read_signal 로 같은 (action, reasoning, raw_decision) 를 얻는다.
이 파일 하나가 실주문을 결정하므로 아래 검증 중 하나라도 실패하면 예외를 던진다
-- main.py 의 기존 except 경로가 텔레그램 경고 후 그 종목을 건너뛴다(주문 없음).
스키마: docs/signals-schema.md
"""

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

from orchestrator.decision_mapping import normalize_decision

SCHEMA_VERSION = 1
SIGNALS_DIR = os.path.join("data", "signals")
MAX_AGE = timedelta(hours=12)
ACTIONS = {"BUY", "SELL", "HOLD"}
RATINGS = {"buy", "overweight", "hold", "underweight", "sell"}


class SignalFileError(Exception):
    """신호 파일이 없거나, 깨졌거나, 오래됐거나, 스키마에 맞지 않는다."""


def _parse_ts(value, field):
    try:
        ts = datetime.fromisoformat(str(value))
    except ValueError:
        raise SignalFileError(f"{field} 형식 오류: {value!r}") from None
    if ts.tzinfo is None:
        raise SignalFileError(f"{field} 에 시간대가 없습니다: {value!r}")
    return ts


def read_signal(ticker, run_date, signals_dir=SIGNALS_DIR, now=None):
    path = os.path.join(signals_dir, f"{run_date}.json")
    try:
        with open(path, "rb") as f:
            blob = f.read()
    except FileNotFoundError:
        raise SignalFileError(f"신호 파일 없음: {path}") from None
    print(f"[signal-file] {ticker} {path} sha256={hashlib.sha256(blob).hexdigest()}", flush=True)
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
    now = now or datetime.now(timezone.utc)
    if now > _parse_ts(doc.get("valid_until"), "valid_until"):
        raise SignalFileError(f"valid_until 지남: {doc.get('valid_until')}")
    if now - _parse_ts(doc.get("generated_at"), "generated_at") > MAX_AGE:
        raise SignalFileError(f"generated_at 이 {MAX_AGE} 보다 오래됨: {doc.get('generated_at')}")

    signals = doc.get("signals")
    if not isinstance(signals, list):
        raise SignalFileError("signals 가 리스트가 아닙니다")
    matches = [s for s in signals if isinstance(s, dict) and s.get("ticker") == ticker]
    if not matches:
        raise SignalFileError(f"{ticker} 신호가 파일에 없습니다")
    if len(matches) > 1:
        raise SignalFileError(f"{ticker} 신호가 {len(matches)}개 -- 모호하여 거부")
    sig = matches[0]

    action = sig.get("action")
    rating = str(sig.get("rating", ""))
    if action not in ACTIONS:
        raise SignalFileError(f"{ticker} action 이 enum 밖: {action!r}")
    if rating.lower() not in RATINGS:
        raise SignalFileError(f"{ticker} rating 이 enum 밖: {rating!r}")
    if normalize_decision(rating) != action:
        raise SignalFileError(f"{ticker} rating {rating} 와 action {action} 가 모순")
    return action, str(sig.get("reasoning", "")), rating
