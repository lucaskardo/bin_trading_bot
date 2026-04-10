"""Tests for scripts/money_truth_audit.py."""
import sqlite3
import pytest
from scripts.money_truth_audit import run_audit


def _make_db(tmp_path):
    from state.db import init_db
    conn = init_db(tmp_path / "test.db")
    conn.execute("UPDATE portfolio SET bankroll=1000.0, cash_available=1000.0 WHERE id=1")
    conn.commit()
    conn.close()
    return str(tmp_path / "test.db")


def test_clean_db_passes(tmp_path):
    """Empty DB with correct portfolio row → all checks pass."""
    db_path = _make_db(tmp_path)
    result = run_audit(db_path)
    assert result["errors"] == [], f"Unexpected errors: {result['errors']}"


def test_detects_won_negative_pnl(tmp_path):
    """WON position with negative PnL → error."""
    from state.db import init_db
    conn = init_db(tmp_path / "test.db")
    conn.execute("UPDATE portfolio SET bankroll=1000.0, cash_available=1000.0 WHERE id=1")
    conn.execute(
        """INSERT INTO positions
           (ticker, city, target_date, market_type, side, entry_price, current_price,
            size_usd, status, strategy_name, exchange, high_f, opened_at, realized_pnl,
            source_env)
           VALUES ('T1','NYC','2026-01-01','above','YES',0.5,1.0,
                   100.0,'WON','value_entry','polymarket',80.0,
                   datetime('now'),-10.0,'paper')"""
    )
    conn.commit()
    conn.close()
    result = run_audit(str(tmp_path / "test.db"))
    assert any("WON" in e and "negative" in e for e in result["errors"]), (
        f"Expected WON negative pnl error, got: {result['errors']}"
    )


def test_detects_lost_positive_pnl(tmp_path):
    """LOST position with positive PnL → error."""
    from state.db import init_db
    conn = init_db(tmp_path / "test.db")
    conn.execute("UPDATE portfolio SET bankroll=1000.0, cash_available=1000.0 WHERE id=1")
    conn.execute(
        """INSERT INTO positions
           (ticker, city, target_date, market_type, side, entry_price, current_price,
            size_usd, status, strategy_name, exchange, high_f, opened_at, realized_pnl,
            source_env)
           VALUES ('T2','NYC','2026-01-01','above','YES',0.5,0.0,
                   100.0,'LOST','value_entry','polymarket',80.0,
                   datetime('now'),10.0,'paper')"""
    )
    conn.commit()
    conn.close()
    result = run_audit(str(tmp_path / "test.db"))
    assert any("LOST" in e and "positive" in e for e in result["errors"]), (
        f"Expected LOST positive pnl error, got: {result['errors']}"
    )


def test_detects_invalid_open_position_size(tmp_path):
    """Open position with size_usd=0 → error."""
    from state.db import init_db
    conn = init_db(tmp_path / "test.db")
    conn.execute("UPDATE portfolio SET bankroll=1000.0, cash_available=1000.0 WHERE id=1")
    conn.execute(
        """INSERT INTO positions
           (ticker, city, target_date, market_type, side, entry_price, current_price,
            size_usd, status, strategy_name, exchange, high_f, opened_at)
           VALUES ('T3','NYC','2026-01-01','above','YES',0.5,0.5,
                   0.0,'HOLDING','value_entry','polymarket',80.0,datetime('now'))"""
    )
    conn.commit()
    conn.close()
    result = run_audit(str(tmp_path / "test.db"))
    assert any("size_usd" in e or "invalid" in e.lower() for e in result["errors"]), (
        f"Expected invalid size error, got: {result['errors']}"
    )
