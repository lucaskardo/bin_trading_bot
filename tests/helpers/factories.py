"""Canonical test factories for the weather trading bot.

These satisfy all NOT NULL columns and FK constraints so individual tests
never need to guess the schema. Update these when the schema changes.
"""
import uuid
from datetime import datetime, timezone


def _now():
    return datetime.now(timezone.utc).isoformat()


def _uid():
    return uuid.uuid4().hex[:12]


def make_db(tmp_path):
    from state.db import init_db
    conn = init_db(tmp_path / "test.db")
    conn.execute("PRAGMA foreign_keys = OFF")
    return conn


def make_market(conn, *, ticker=None, city="NYC", target_date="2026-06-01",
                market_type="above", high_f=75.0, exchange="polymarket", status="open"):
    ticker = ticker or f"MKT-{_uid()}"
    conn.execute(
        """INSERT OR IGNORE INTO markets
           (ticker, city, target_date, market_type, high_f, exchange, status, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (ticker, city, target_date, market_type, high_f, exchange, status, _now(), _now())
    )
    conn.commit()
    row = conn.execute("SELECT id FROM markets WHERE ticker=?", (ticker,)).fetchone()
    return {"id": row[0] if row else ticker, "ticker": ticker, "city": city,
            "target_date": target_date, "market_type": market_type, "high_f": high_f,
            "exchange": exchange}


def make_forecast(conn, *, city="NYC", target_date="2026-06-01", model_name="GFS",
                  predicted_high_f=75.0, run_id=None, publish_time=None,
                  fetched_at=None, source_env="paper"):
    run_id = run_id or _uid()
    fetched_at = fetched_at or _now()
    publish_time = publish_time or fetched_at
    conn.execute(
        """INSERT OR IGNORE INTO forecasts
           (city, target_date, model_name, predicted_high_f, run_id, publish_time,
            source_url, fetched_at, source_env)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (city, target_date, model_name, predicted_high_f, run_id, publish_time,
         "test://factory", fetched_at, source_env)
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM forecasts WHERE city=? AND target_date=? AND model_name=? ORDER BY id DESC LIMIT 1",
        (city, target_date, model_name)
    ).fetchone()
    return row[0] if row else None


def make_settlement(conn, *, city="NYC", target_date="2026-06-01", actual_high_f=76.0):
    conn.execute(
        "INSERT OR REPLACE INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at) VALUES (?,?,?,?,?)",
        (city, target_date, actual_high_f, "KJFK", _now())
    )
    conn.commit()


def make_position(conn, *, city="NYC", target_date="2026-06-01", side="YES",
                  size_usd=50.0, entry_price=0.45, status="WON", realized_pnl=0.50,
                  edge_at_entry=0.08, lead_hours_at_entry=24.0, strategy_name="value_entry",
                  cycle_id=None, source_env="paper", **extra):
    ticker = f"MKT-{_uid()}"
    vals = {
        "strategy_name": strategy_name, "ticker": ticker, "city": city,
        "target_date": target_date, "side": side, "size_usd": size_usd,
        "entry_price": entry_price, "status": status, "realized_pnl": realized_pnl,
        "edge_at_entry": edge_at_entry, "lead_hours_at_entry": lead_hours_at_entry,
        "opened_at": _now(), "closed_at": _now(), "updated_at": _now(),
        "cycle_id": cycle_id, "source_env": source_env,
    }
    vals.update(extra)
    cols = ", ".join(vals.keys())
    placeholders = ", ".join("?" * len(vals))
    conn.execute(f"INSERT INTO positions ({cols}) VALUES ({placeholders})", tuple(vals.values()))
    conn.commit()
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def make_signal_log_row(conn, *, city="NYC", target_date="2026-06-01", ticker=None,
                        fair_value=0.55, market_price=0.45, executable_edge=0.08,
                        side="YES", cycle_id=None, source_env="paper", signal_uid=None,
                        decision_margin=0.03, rejection_reason=None, cycle_number=1):
    ticker = ticker or f"MKT-{_uid()}"
    signal_uid = signal_uid or _uid()
    conn.execute(
        """INSERT INTO signal_log
           (cycle_number, timestamp, city, target_date, ticker, market_type,
            fair_value, market_price, executable_edge, side, rejection_reason,
            confidence, strategy_name, cycle_id, source_env, signal_uid, decision_margin)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (cycle_number, _now(), city, target_date, ticker, "above",
         fair_value, market_price, executable_edge, side, rejection_reason,
         0.7, "value_entry", cycle_id, source_env, signal_uid, decision_margin)
    )
    conn.commit()
    return signal_uid


def make_residual(conn, *, forecast_id, city="NYC", target_date="2026-06-01",
                  model_name="GFS", lead_bucket="medium", season="MAM",
                  predicted_f=75.0, actual_f=76.0):
    residual = predicted_f - actual_f
    conn.execute(
        """INSERT OR IGNORE INTO forecast_residuals
           (forecast_id, city, target_date, model_name, lead_bucket, season,
            predicted_f, actual_f, residual_f, abs_residual_f, consensus_f, recorded_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (forecast_id, city, target_date, model_name, lead_bucket, season,
         predicted_f, actual_f, residual, abs(residual), predicted_f, _now())
    )
    conn.commit()
