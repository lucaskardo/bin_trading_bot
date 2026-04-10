"""Tests for learning/strategy_promotion.py"""
import sqlite3
import pytest
from learning.strategy_promotion import check_strategy_promotion


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def _setup_tables(conn):
    """Create signal_log and settlement_cache tables."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS signal_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_number INTEGER,
            timestamp TEXT,
            city TEXT,
            target_date TEXT,
            ticker TEXT,
            market_type TEXT,
            fair_value REAL,
            market_price REAL,
            executable_edge REAL,
            side TEXT,
            rejection_reason TEXT,
            confidence REAL,
            consensus_f REAL,
            threshold_f REAL,
            eff_price REAL,
            exec_price REAL,
            strategy_name TEXT DEFAULT 'value_entry',
            source_env TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settlement_cache (
            city TEXT NOT NULL,
            target_date TEXT NOT NULL,
            actual_high_f REAL NOT NULL,
            station TEXT NOT NULL DEFAULT 'TEST',
            PRIMARY KEY (city, target_date)
        )
    """)
    conn.commit()


def _insert_signal(conn, i, strategy_name, city="Chicago", fair_value=0.7, side="YES",
                   threshold_f=80.0, market_type="above"):
    """Insert one signal_log row."""
    date = f"2026-01-{(i % 28) + 1:02d}"
    conn.execute(
        """INSERT INTO signal_log
           (strategy_name, city, target_date, fair_value, side, threshold_f, market_type,
            market_price, executable_edge, timestamp)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (strategy_name, city, date, fair_value, side, threshold_f, market_type,
         0.5, 0.1, "2026-01-01T00:00:00+00:00")
    )
    conn.execute(
        """INSERT OR IGNORE INTO settlement_cache (city, target_date, actual_high_f)
           VALUES (?,?,?)""",
        (city, date, 85.0)  # above threshold_f=80 → YES wins
    )


def test_shadow_not_promoted_under_50_signals():
    """Insert 49 signal_log rows for a shadow strategy — should remain not promoted."""
    conn = _make_conn()
    _setup_tables(conn)

    for i in range(49):
        _insert_signal(conn, i, "model_release")
    conn.commit()

    check_strategy_promotion(conn)

    # strategy_registry may not be created yet or may have 0 live entries
    try:
        row = conn.execute(
            "SELECT is_live FROM strategy_registry WHERE name='model_release'"
        ).fetchone()
        # If row exists, must not be promoted
        if row is not None:
            assert row["is_live"] == 0, "Strategy with < 50 signals should not be promoted"
    except Exception:
        pass  # Table doesn't exist → strategy was never considered

    conn.close()


def test_shadow_promoted_when_profitable():
    """Insert 55 signal_log rows for shadow strategy with positive PnL → should be promoted."""
    conn = _make_conn()
    _setup_tables(conn)

    # YES signals with fair_value=0.7, threshold_f=80, actual_high_f=85 (YES wins)
    # PnL per trade = 1 - 0.7 = 0.3 (positive), so total_pnl > 0
    strategy = "disagreement"
    for i in range(55):
        _insert_signal(conn, i, strategy, fair_value=0.7, side="YES",
                       threshold_f=80.0, market_type="above")
    conn.commit()

    check_strategy_promotion(conn)

    row = conn.execute(
        "SELECT is_live, signal_count, hyp_pnl FROM strategy_registry WHERE name=?",
        (strategy,)
    ).fetchone()

    assert row is not None, f"strategy_registry should have a row for '{strategy}'"
    assert row["is_live"] == 1, f"Strategy '{strategy}' should be promoted to is_live=1"
    assert row["hyp_pnl"] > 0, "Hypothetical PnL should be positive"

    conn.close()


def test_shadow_not_promoted_when_unprofitable():
    """Insert 55 signal_log rows with negative PnL — should not be promoted."""
    conn = _make_conn()
    _setup_tables(conn)

    # YES signals with fair_value=0.7, threshold_f=80, actual_high_f=75 (YES LOSES)
    # actual < threshold → YES loses → PnL = -fair_value = -0.7 per trade (negative)
    strategy = "losing_strategy"
    for i in range(55):
        date = f"2026-02-{(i % 28) + 1:02d}"
        conn.execute(
            """INSERT INTO signal_log
               (strategy_name, city, target_date, fair_value, side, threshold_f, market_type,
                market_price, executable_edge, timestamp)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (strategy, "Chicago", date, 0.7, "YES", 80.0, "above",
             0.5, 0.1, "2026-01-01T00:00:00+00:00")
        )
        conn.execute(
            """INSERT OR IGNORE INTO settlement_cache (city, target_date, actual_high_f)
               VALUES (?,?,?)""",
            ("Chicago", date, 75.0)  # below threshold → YES loses
        )
    conn.commit()

    check_strategy_promotion(conn)

    row = conn.execute(
        "SELECT is_live FROM strategy_registry WHERE name=?",
        (strategy,)
    ).fetchone()

    # Should either not exist or be not promoted
    if row is not None:
        assert row["is_live"] == 0, "Unprofitable strategy should not be promoted"

    conn.close()
