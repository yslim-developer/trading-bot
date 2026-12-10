import sqlite3
import time
from datetime import date, datetime


def init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS runs (
            run_date TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            circuit_breaker_triggered INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT NOT NULL,
            ticker TEXT NOT NULL,
            action TEXT NOT NULL,
            amount_usd REAL NOT NULL,
            approved INTEGER NOT NULL,
            reason TEXT NOT NULL,
            placed INTEGER NOT NULL DEFAULT 0,
            order_id TEXT,
            quantity TEXT
        )
        """
    )
    # CREATE TABLE IF NOT EXISTS 는 기존 테이블에 컬럼을 추가하지 않는다 --
    # quantity 이전(2026-08-23 전) 스키마로 만든 DB는 여기서 보정하지 않으면
    # mark_order_placed 가 "no such column: quantity" 로 매번 실패해 체결된
    # 주문이 placed=0 으로 남는다 (같은 날 재실행 시 중복 주문 방지도 무력화).
    order_columns = {row[1] for row in conn.execute("PRAGMA table_info(orders)")}
    if "quantity" not in order_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN quantity TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS holdings (
            snapshot_date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            quantity TEXT NOT NULL,
            avg_price_usd REAL,
            market_value_usd REAL,
            PRIMARY KEY (snapshot_date, symbol)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS regime_signals (
            signal_date TEXT PRIMARY KEY,
            raw_risk_off INTEGER NOT NULL,
            raw_risk_on INTEGER NOT NULL,
            qqq_close REAL,
            sma200 REAL,
            sma50 REAL,
            vix REAL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS regime_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            regime TEXT NOT NULL,
            since_date TEXT NOT NULL,
            pending_inverse_buy INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def has_run_completed_today(conn, run_date):
    row = conn.execute(
        "SELECT status FROM runs WHERE run_date = ?", (run_date,)
    ).fetchone()
    return row is not None and row[0] == "completed"


def mark_run_started(conn, run_date):
    existing = conn.execute(
        "SELECT circuit_breaker_triggered FROM runs WHERE run_date = ?", (run_date,)
    ).fetchone()
    circuit_breaker_triggered = existing[0] if existing else 0
    conn.execute(
        "INSERT OR REPLACE INTO runs (run_date, status, circuit_breaker_triggered) "
        "VALUES (?, 'started', ?)",
        (run_date, circuit_breaker_triggered),
    )
    conn.commit()


def mark_run_completed(conn, run_date):
    conn.execute("UPDATE runs SET status = 'completed' WHERE run_date = ?", (run_date,))
    conn.commit()


def is_circuit_breaker_triggered_today(conn, run_date):
    row = conn.execute(
        "SELECT circuit_breaker_triggered FROM runs WHERE run_date = ?", (run_date,)
    ).fetchone()
    return row is not None and row[0] == 1


def mark_circuit_breaker_triggered(conn, run_date):
    conn.execute(
        "UPDATE runs SET circuit_breaker_triggered = 1 WHERE run_date = ?", (run_date,)
    )
    conn.commit()


def record_order(conn, run_date, ticker, action, amount_usd, approved, reason):
    conn.execute(
        "INSERT INTO orders (run_date, ticker, action, amount_usd, approved, reason) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (run_date, ticker, action, amount_usd, int(approved), reason),
    )
    conn.commit()


def mark_order_placed(conn, run_date, ticker, action, order_id, quantity=None):
    conn.execute(
        "UPDATE orders SET placed = 1, order_id = ?, quantity = ? WHERE id = ("
        "  SELECT id FROM orders"
        "  WHERE run_date = ? AND ticker = ? AND action = ? AND placed = 0"
        "  ORDER BY id DESC LIMIT 1"
        ")",
        (order_id, quantity, run_date, ticker, action),
    )
    conn.commit()


def mark_order_placed_with_retry(
    conn, run_date, ticker, action, order_id, quantity=None, attempts=3, delay_seconds=0.2
):
    """mark_order_placed를 몇 번 재시도한다.

    체결 직후 로컬 DB 기록 실패는 대개 일시적(락 경합 등)이라, 몇 번의 짧은
    재시도로 조용히 성공하는 경우가 많다. 재시도가 모두 실패하면 마지막
    예외를 그대로 전파해 호출부가 "체결됐으나 로컬 기록 실패" 알림을 보내게 한다.
    """
    last_exc = None
    for attempt in range(attempts):
        try:
            mark_order_placed(conn, run_date, ticker, action, order_id, quantity=quantity)
            return
        except Exception as exc:
            last_exc = exc
            if attempt < attempts - 1:
                time.sleep(delay_seconds)
    raise last_exc


def has_order_been_placed(conn, run_date, ticker, action):
    row = conn.execute(
        "SELECT 1 FROM orders WHERE run_date = ? AND ticker = ? AND action = ? AND placed = 1",
        (run_date, ticker, action),
    ).fetchone()
    return row is not None


def placed_tickers(conn, run_date):
    """run_date(세션 키)에 실제로 주문이 나간 티커 집합."""
    rows = conn.execute(
        "SELECT DISTINCT ticker FROM orders WHERE run_date = ? AND placed = 1", (run_date,)
    )
    return {row[0] for row in rows}


def record_holdings(conn, snapshot_date, items):
    """토스 /holdings items 를 그날 스냅샷으로 저장한다 (같은 날 재실행 시 통째로 교체).

    quantity 는 소수점 주식 수량을 float 왕복 없이 원문 문자열 그대로 보관한다.
    """
    conn.execute("DELETE FROM holdings WHERE snapshot_date = ?", (snapshot_date,))
    conn.executemany(
        "INSERT INTO holdings (snapshot_date, symbol, quantity, avg_price_usd, market_value_usd) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (
                snapshot_date,
                item["symbol"],
                str(item["quantity"]),
                float(item["averagePurchasePrice"]) if item.get("averagePurchasePrice") else None,
                float(item["marketValue"]["amount"]),
            )
            for item in items
        ],
    )
    conn.commit()


def _ensure_regime_row(conn):
    conn.execute(
        "INSERT OR IGNORE INTO regime_state (id, regime, since_date, pending_inverse_buy, updated_at) "
        "VALUES (1, 'risk_on', ?, 0, ?)",
        (date.today().isoformat(), datetime.now().isoformat()),
    )


def get_current_regime(conn):
    """(regime, pending_inverse_buy) 반환. 행이 없으면 ('risk_on', 0)."""
    row = conn.execute(
        "SELECT regime, pending_inverse_buy FROM regime_state WHERE id = 1"
    ).fetchone()
    if row is None:
        return ("risk_on", 0)
    return (row[0], row[1])


def set_regime(conn, regime, since_date):
    """레짐을 갱신한다. 레짐이 실제로 바뀔 때만 since_date 를 갱신하고,
    같은 레짐 재설정이면 updated_at 만 갱신한다 (pending 플래그는 건드리지 않음)."""
    _ensure_regime_row(conn)
    current = conn.execute("SELECT regime FROM regime_state WHERE id = 1").fetchone()[0]
    now = datetime.now().isoformat()
    if current != regime:
        conn.execute(
            "UPDATE regime_state SET regime = ?, since_date = ?, updated_at = ? WHERE id = 1",
            (regime, since_date, now),
        )
    else:
        conn.execute("UPDATE regime_state SET updated_at = ? WHERE id = 1", (now,))
    conn.commit()


def set_pending_inverse_buy(conn, value):
    _ensure_regime_row(conn)
    conn.execute(
        "UPDATE regime_state SET pending_inverse_buy = ?, updated_at = ? WHERE id = 1",
        (int(value), datetime.now().isoformat()),
    )
    conn.commit()


def record_regime_signal(conn, signal_date, raw_risk_off, raw_risk_on, qqq_close, sma200, sma50, vix):
    conn.execute(
        "INSERT OR REPLACE INTO regime_signals "
        "(signal_date, raw_risk_off, raw_risk_on, qqq_close, sma200, sma50, vix) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (signal_date, int(raw_risk_off), int(raw_risk_on), qqq_close, sma200, sma50, vix),
    )
    conn.commit()


def count_consecutive_signal(conn, as_of_date, kind):
    """as_of_date(포함) 이전 날짜들에서 raw_{kind} 가 연속 1인 일수."""
    col = "raw_risk_off" if kind == "risk_off" else "raw_risk_on"
    rows = conn.execute(
        f"SELECT {col} FROM regime_signals WHERE signal_date <= ? ORDER BY signal_date DESC",
        (as_of_date,),
    ).fetchall()
    count = 0
    for (value,) in rows:
        if value == 1:
            count += 1
        else:
            break
    return count
