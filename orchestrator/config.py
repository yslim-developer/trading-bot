import os
from datetime import date
from dataclasses import dataclass, fields

import yaml
from dotenv import load_dotenv

from orchestrator.risk_engine import RiskLimits


@dataclass
class RegimeSwitchConfig:
    enabled: bool = False
    proxy_ticker: str = "QQQ"
    inverse_ticker: str = "PSQ"
    sma_long: int = 200
    sma_short: int = 50
    vix_threshold: float = 25.0
    confirm_days: int = 2
    max_deploy_pct: float = 90.0


@dataclass
class AppConfig:
    watchlist: list
    risk_limits: RiskLimits
    run_time_kst: str
    toss_client_id: str
    toss_client_secret: str
    telegram_bot_token: str
    telegram_chat_id: str
    healthcheck_ping_url: str
    approval_enabled: bool
    approval_timeout_minutes: int
    regime_switch: RegimeSwitchConfig
    trade_time_et: str = ""  # "HH:MM" 미국 동부 -- 빈 값이면 기다리지 않음
    analysis_source: str = "file"  # file: data/signals/<date>.json, api: TradingAgents 컨테이너(롤백용)
    universe_file: str = "universe.txt"  # file 모드 비보유 회전 종목 후보 범위
    rotating_slots: int | None = None  # 비보유 종목 수 상한. None 이면 max(3, watchlist 수 - 보유 수)
    recent_days: int = 5  # 최근 N일 안에 분석한 비보유 종목 재선정 시 경고
    # 마감 전 세션 (python -m orchestrator.main --session close)
    close_trade_time_et: str = "14:45"  # 이 시각(ET)까지 기다렸다가 매매
    close_cutoff_et: str = "14:55"  # 이 시각(ET) 이후 또는 정규장 끝 60분 전 이후엔 주문 안 냄
    close_block_open_traded: bool = True  # 오전 세션에 주문 나간 종목은 마감 전 세션에서 매수/매도 안 함


def _active_extra_watchlist(raw, today):
    """extra_watchlist.until(YYYY-MM-DD, 당일 포함)까지만 종목을 덧붙인다 -- 기간 한정 확장이
    날짜가 지나면 손으로 되돌리지 않아도 자동으로 빠지게 한다."""
    extra = raw.get("extra_watchlist") or {}
    if extra.get("until") and today <= str(extra["until"]):
        return list(extra.get("tickers", []))
    return []


def load_config(config_path="config.yaml", env_path=".env", today=None):
    load_dotenv(env_path)
    with open(config_path, encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    risk_limits = RiskLimits(
        buy_cash_ratio=raw["risk_limits"]["buy_cash_ratio"],
        max_position_pct=raw["risk_limits"]["max_position_pct"],
        daily_loss_circuit_pct=raw["risk_limits"]["daily_loss_circuit_pct"],
        max_concurrent_positions=raw["risk_limits"]["max_concurrent_positions"],
    )

    approval = raw.get("approval", {})

    analysis = raw.get("analysis") or {}
    analysis_source = analysis.get("source", "file")
    if analysis_source not in ("file", "api"):
        raise ValueError(f"analysis.source 는 file 또는 api: {analysis_source!r}")

    close = raw["schedule"].get("close_session") or {}

    regime_switch_raw = raw.get("regime_switch", {})
    known = {f.name for f in fields(RegimeSwitchConfig)}
    regime_switch = RegimeSwitchConfig(
        **{k: v for k, v in regime_switch_raw.items() if k in known}
    )

    return AppConfig(
        watchlist=raw["watchlist"] + _active_extra_watchlist(raw, today or date.today().isoformat()),
        risk_limits=risk_limits,
        run_time_kst=raw["schedule"]["run_time_kst"],
        toss_client_id=os.environ["TOSS_CLIENT_ID"],
        toss_client_secret=os.environ["TOSS_CLIENT_SECRET"],
        telegram_bot_token=os.environ["TELEGRAM_BOT_TOKEN"],
        telegram_chat_id=os.environ["TELEGRAM_CHAT_ID"],
        healthcheck_ping_url=os.environ.get("HEALTHCHECK_PING_URL", ""),
        approval_enabled=approval.get("enabled", False),
        approval_timeout_minutes=approval.get("timeout_minutes", 20),
        regime_switch=regime_switch,
        trade_time_et=raw["schedule"].get("trade_time_et", ""),
        analysis_source=analysis_source,
        universe_file=analysis.get("universe_file", "universe.txt"),
        rotating_slots=analysis.get("rotating_slots"),
        recent_days=analysis.get("recent_days", 5),
        close_trade_time_et=close.get("trade_time_et", "14:45"),
        close_cutoff_et=close.get("cutoff_et", "14:55"),
        close_block_open_traded=close.get("block_tickers_traded_in_open", True),
    )
