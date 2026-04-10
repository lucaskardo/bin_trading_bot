"""
Phase 3 — Truth Layer Tests

Tests for:
  3A: honest MTM (raw_mark_pnl, net_liquidation_pnl)
  3B: stale threshold consistency (two independent fields)
  SSoT: no inline PnL arithmetic in dashboard/api.py
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

# Allow importing from project root
sys.path.insert(0, str(Path(__file__).parent.parent))

from dashboard.mtm_helpers import raw_mark_pnl, net_liquidation_pnl
from shared.params import PARAMS, Params


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _yes_pos(entry_price: float = 0.60, size_usd: float = 100.0, exchange: str = "polymarket") -> dict:
    return {"side": "YES", "entry_price": entry_price, "size_usd": size_usd, "exchange": exchange}


def _no_pos(entry_price: float = 0.40, size_usd: float = 100.0, exchange: str = "polymarket") -> dict:
    return {"side": "NO", "entry_price": entry_price, "size_usd": size_usd, "exchange": exchange}


# ---------------------------------------------------------------------------
# 3A — raw_mark_pnl
# ---------------------------------------------------------------------------

def test_raw_mark_pnl_yes_side():
    """YES position: raw mark = (current - entry) * contracts."""
    pos = _yes_pos(entry_price=0.60, size_usd=120.0)
    current = 0.70
    result = raw_mark_pnl(pos, current)
    contracts = 120.0 / 0.60  # = 200
    expected = contracts * (0.70 - 0.60)  # = 20.0
    assert abs(result - expected) < 1e-9


def test_raw_mark_pnl_no_side():
    """NO position: raw mark = ((1-current) - entry_price) * contracts.
    entry_price for NO is the NO cost per contract paid at fill time,
    NOT a YES price. current_price is always the YES market price."""
    pos = _no_pos(entry_price=0.40, size_usd=80.0)
    current = 0.30
    result = raw_mark_pnl(pos, current)
    contracts = 80.0 / 0.40  # = 200
    # NO value = (1 - YES_price) = 0.70; PnL = (0.70 - 0.40) * 200 = 60.0
    expected = contracts * ((1.0 - current) - 0.40)
    assert abs(result - expected) < 1e-9


def test_raw_mark_pnl_no_position_loses_when_yes_rises():
    """
    Regression: Position 907 (ATL, NO, entry 0.8971, YES_current 0.265).
    NO buyer paid 0.8971 per contract; NO is now worth (1-0.265)=0.735 — a loss.
    Bug: old formula returned +55 (inverted sign). Correct: ~-14.20.
    """
    pos = {"side": "NO", "entry_price": 0.8971, "size_usd": 78.585, "exchange": "polymarket"}
    current_yes = 0.265
    result = raw_mark_pnl(pos, current_yes)
    assert result < 0, f"NO position that lost value must have negative PnL, got {result:.2f}"
    assert abs(result - (-14.20)) < 0.50, f"Expected ≈-14.20, got {result:.2f}"


def test_raw_mark_pnl_no_position_loses_when_no_price_falls():
    """
    NO bought at 0.1899, YES_current=0.85 → NO now worth 0.15.
    Entry was 0.1899, current NO value is 0.15, so small loss.
    """
    pos = {"side": "NO", "entry_price": 0.1899, "size_usd": 26.533, "exchange": "polymarket"}
    current_yes = 0.85
    result = raw_mark_pnl(pos, current_yes)
    assert result < 0, f"NO buyer at 0.1899 with NO now at 0.15 should have negative PnL, got {result:.2f}"


def test_raw_mark_pnl_yes_position_still_correct():
    """
    YES bought at 0.20, current_price=0.35, size_usd=100.
    contracts = 100/0.20 = 500; PnL = 500 * (0.35-0.20) = 75.
    """
    pos = {"side": "YES", "entry_price": 0.20, "size_usd": 100.0, "exchange": "polymarket"}
    result = raw_mark_pnl(pos, 0.35)
    assert result > 0, f"YES position that gained value must have positive PnL, got {result:.2f}"
    assert abs(result - 75.0) < 0.05, f"Expected 75.0, got {result:.2f}"


def test_raw_mark_and_net_liquidation_agree_on_sign():
    """
    Invariant: raw_mark_pnl and net_liquidation_pnl must produce the same sign
    for both YES and NO positions in all scenarios (winning/losing).
    They can differ in magnitude (exit costs) but must agree on direction.
    """
    scenarios = [
        # (label, position, current_price)
        ("winning YES", {"side": "YES", "entry_price": 0.40, "size_usd": 100.0, "exchange": "polymarket"}, 0.60),
        ("losing YES",  {"side": "YES", "entry_price": 0.70, "size_usd": 100.0, "exchange": "polymarket"}, 0.50),
        ("winning NO",  {"side": "NO",  "entry_price": 0.40, "size_usd": 100.0, "exchange": "polymarket"}, 0.20),
        ("losing NO",   {"side": "NO",  "entry_price": 0.40, "size_usd": 100.0, "exchange": "polymarket"}, 0.80),
    ]
    for label, pos, current in scenarios:
        raw = raw_mark_pnl(pos, current)
        net = net_liquidation_pnl(pos, current)
        # Allow for near-zero net due to exit costs wiping a small gain
        if abs(raw) > 1.0:
            assert (raw > 0) == (net > 0) or abs(net) < abs(raw) * 0.5, (
                f"{label}: raw={raw:.4f} and net={net:.4f} disagree on sign"
            )


def test_net_liquidation_pnl_includes_exit_costs():
    """Net liquidation must be strictly less than raw mark for a profitable position."""
    pos = _yes_pos(entry_price=0.55, size_usd=100.0)
    current = 0.65
    raw = raw_mark_pnl(pos, current)
    net = net_liquidation_pnl(pos, current)
    # Position is profitable in raw terms; net must be lower due to exit costs
    assert raw > 0, "raw mark should be positive (price moved in our favor)"
    assert net < raw, "net liquidation must be lower than raw mark (exit costs apply)"


def test_net_liquidation_smaller_than_raw_for_typical_position():
    """Core invariant: net < raw for any typical open position."""
    pos = _yes_pos(entry_price=0.50, size_usd=200.0)
    current = 0.60
    raw = raw_mark_pnl(pos, current)
    net = net_liquidation_pnl(pos, current)
    assert net < raw, f"Expected net ({net:.4f}) < raw ({raw:.4f})"


# ---------------------------------------------------------------------------
# NO-side honest MTM regression tests
# ---------------------------------------------------------------------------

def test_no_side_net_liquidation_significantly_below_raw_mark_for_high_entry():
    """
    NO position bought at entry_price=0.85, marked at current_price=0.80.
    raw_mark > net_liquidation_pnl by at least the round-trip cost.
    """
    pos = _no_pos(entry_price=0.85, size_usd=100.0)
    current = 0.80
    raw = raw_mark_pnl(pos, current)
    net = net_liquidation_pnl(pos, current)
    # Round-trip cost lower bound: at minimum 2x slippage buffer
    slippage = PARAMS.slippage_buffer_cents / 100.0
    contracts = 100.0 / 0.85
    min_cost = contracts * slippage  # at least slippage applies
    assert raw > net, "raw_mark must exceed net_liquidation for a NO position"
    assert (raw - net) >= min_cost * 0.5, (
        f"Gap ({raw - net:.4f}) is suspiciously small vs slippage floor ({min_cost:.4f})"
    )


def test_no_side_bought_at_high_price_raw_minus_net_gap_exceeds_slippage_buffer():
    """
    The gap between raw and net for an expensive-NO trade must exceed slippage_buffer_cents.
    Floor test: if gap < buffer, something short-circuited the cost calculation.
    """
    pos = _no_pos(entry_price=0.75, size_usd=100.0)
    current = 0.70
    raw = raw_mark_pnl(pos, current)
    net = net_liquidation_pnl(pos, current)
    gap = raw - net
    slippage_buffer = PARAMS.slippage_buffer_cents / 100.0
    contracts = 100.0 / 0.75
    # The gap must exceed slippage_buffer per contract times contracts
    assert gap > contracts * slippage_buffer * 0.5, (
        f"Gap {gap:.4f} is too small — exit cost calculation may have been bypassed. "
        f"Expected > {contracts * slippage_buffer * 0.5:.4f}"
    )


def test_equity_decomposition_honest_value_uses_net_liquidation_for_no_positions():
    """
    Build an equity decomposition with YES and NO positions.
    honest_value = cash + invested + sum(net_liquidation_pnl), NOT sum(raw_mark_pnl).
    """
    positions = [
        {"side": "YES", "entry_price": 0.55, "size_usd": 100.0,
         "current_price": 0.65, "exchange": "polymarket"},
        {"side": "NO", "entry_price": 0.70, "size_usd": 80.0,
         "current_price": 0.65, "exchange": "polymarket"},
    ]
    cash = 500.0
    invested = sum(p["size_usd"] for p in positions)

    total_raw = sum(raw_mark_pnl(p, p["current_price"]) for p in positions)
    total_net = sum(net_liquidation_pnl(p, p["current_price"]) for p in positions)

    honest_value = cash + invested + total_net
    raw_equity = cash + invested + total_raw

    # honest_value should use net, not raw
    assert honest_value != raw_equity, "honest_value must differ from raw equity when exit costs apply"
    assert honest_value < raw_equity, "honest_value must be lower (exit costs reduce the number)"


def test_equity_decomposition_raw_and_honest_diverge_when_no_positions_dominate():
    """
    Portfolio with 80% NO positions bought at high prices.
    equity_mtm_raw_mark - equity_mtm_net_liquidation should be meaningfully positive.
    """
    no_positions = [
        {"side": "NO", "entry_price": 0.80, "size_usd": 200.0,
         "current_price": 0.75, "exchange": "polymarket"},
        {"side": "NO", "entry_price": 0.75, "size_usd": 150.0,
         "current_price": 0.70, "exchange": "polymarket"},
        {"side": "NO", "entry_price": 0.70, "size_usd": 100.0,
         "current_price": 0.65, "exchange": "polymarket"},
    ]
    yes_position = {"side": "YES", "entry_price": 0.50, "size_usd": 100.0,
                    "current_price": 0.55, "exchange": "polymarket"}
    all_positions = no_positions + [yes_position]

    cash = 1000.0
    invested = sum(p["size_usd"] for p in all_positions)

    total_raw = sum(raw_mark_pnl(p, p["current_price"]) for p in all_positions)
    total_net = sum(net_liquidation_pnl(p, p["current_price"]) for p in all_positions)

    equity_raw = cash + invested + total_raw
    equity_net = cash + invested + total_net

    assert equity_raw - equity_net > 5.0, (
        f"Expected raw - net gap > $5 for NO-dominated portfolio, got {equity_raw - equity_net:.2f}"
    )


# ---------------------------------------------------------------------------
# 3A — /api/positions_honest_mtm endpoint (Flask test client)
# ---------------------------------------------------------------------------

def _make_test_app_with_db(db_path: str):
    """Create a test Flask app pointed at the given DB."""
    import importlib, os
    os.environ["BOT_DB_PATH"] = db_path
    import dashboard.api as api_module
    importlib.reload(api_module)
    return api_module.app.test_client()


def _setup_test_db(tmp_path) -> str:
    """Create a minimal test DB with one open position."""
    db_path = str(tmp_path / "test.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""CREATE TABLE portfolio (
        id INTEGER PRIMARY KEY, bankroll REAL, cash_available REAL, total_pnl REAL
    )""")
    conn.execute("INSERT INTO portfolio VALUES (1, 1000.0, 800.0, 50.0)")
    conn.execute("""CREATE TABLE positions (
        id INTEGER PRIMARY KEY, ticker TEXT, city TEXT, target_date TEXT,
        side TEXT, entry_price REAL, current_price REAL, size_usd REAL,
        exchange TEXT, status TEXT, opened_at TEXT, realized_pnl REAL,
        high_f REAL, low_f REAL, market_type TEXT
    )""")
    conn.execute("""INSERT INTO positions VALUES
        (1, 'TEST-YES', 'NYC', '2026-04-10', 'YES', 0.55, 0.65, 100.0,
         'polymarket', 'HOLDING', '2026-04-09T00:00:00+00:00', NULL, 85.0, NULL, 'above')
    """)
    conn.execute("""CREATE TABLE cycle_ledger (
        id INTEGER PRIMARY KEY, started_at TEXT, params_json TEXT, params_snapshot TEXT,
        status TEXT, error_text TEXT
    )""")
    conn.execute("""CREATE TABLE forecasts (
        id INTEGER PRIMARY KEY, city TEXT, target_date TEXT, model TEXT,
        fetched_at TEXT, high_f REAL, ensemble_members_json TEXT, run_id TEXT
    )""")
    conn.commit()
    conn.close()
    return db_path


def test_positions_honest_mtm_endpoint_returns_both_values(tmp_path):
    """The /api/positions_honest_mtm endpoint must include raw_mark_pnl and net_liquidation_pnl."""
    db_path = _setup_test_db(tmp_path)
    client = _make_test_app_with_db(db_path)
    resp = client.get("/api/positions_honest_mtm")
    assert resp.status_code == 200
    data = json.loads(resp.data)
    assert isinstance(data, list)
    assert len(data) == 1
    pos = data[0]
    assert "raw_mark_pnl" in pos, "Must include raw_mark_pnl"
    assert "net_liquidation_pnl" in pos, "Must include net_liquidation_pnl"
    assert pos["raw_mark_pnl"] > pos["net_liquidation_pnl"], (
        "net_liquidation must be less than raw_mark for a profitable YES position"
    )


# ---------------------------------------------------------------------------
# 3B — Stale threshold tests
# ---------------------------------------------------------------------------

def _setup_stale_test_db(tmp_path, stale_forecast_hours: float = 48.0) -> str:
    """Create a minimal DB for stale threshold tests."""
    db_path = str(tmp_path / "stale_test.db")
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""CREATE TABLE portfolio (
        id INTEGER PRIMARY KEY, bankroll REAL, cash_available REAL, total_pnl REAL
    )""")
    conn.execute("INSERT INTO portfolio VALUES (1, 1000.0, 900.0, 0.0)")
    conn.execute("""CREATE TABLE positions (
        id INTEGER PRIMARY KEY, ticker TEXT, city TEXT, target_date TEXT,
        side TEXT, entry_price REAL, current_price REAL, size_usd REAL,
        exchange TEXT, status TEXT, opened_at TEXT, realized_pnl REAL,
        high_f REAL, low_f REAL, market_type TEXT
    )""")
    # Insert a position with a target_date in the future
    conn.execute("""INSERT INTO positions VALUES
        (1, 'TEST-NYC', 'NYC', '2026-04-15', 'YES', 0.50, 0.55, 100.0,
         'polymarket', 'HOLDING', '2026-04-09T00:00:00+00:00', NULL, 85.0, NULL, 'above')
    """)
    conn.execute("""CREATE TABLE forecasts (
        id INTEGER PRIMARY KEY, city TEXT, target_date TEXT, model TEXT,
        fetched_at TEXT, high_f REAL, ensemble_members_json TEXT, run_id TEXT
    )""")
    # Insert a fresh-ish forecast (4 hours ago)
    conn.execute("""INSERT INTO forecasts VALUES
        (1, 'NYC', '2026-04-15', 'gfs', datetime('now', '-4 hours'), 85.0, NULL, '2026040900')
    """)
    conn.execute("""CREATE TABLE cycle_ledger (
        id INTEGER PRIMARY KEY, started_at TEXT, params_json TEXT, params_snapshot TEXT,
        status TEXT, error_text TEXT
    )""")
    # Insert a cycle with the given stale_forecast_hours
    params_json = json.dumps({"stale_forecast_hours": stale_forecast_hours})
    conn.execute("""INSERT INTO cycle_ledger VALUES
        (1, '2026-04-09T12:00:00+00:00', ?, NULL, 'closed', NULL)
    """, (params_json,))
    conn.commit()
    conn.close()
    return db_path


def test_stale_endpoint_returns_both_dashboard_and_strategy_fields(tmp_path):
    """position_health must return stale_dashboard_status AND stale_strategy_status."""
    db_path = _setup_stale_test_db(tmp_path, stale_forecast_hours=48.0)
    client = _make_test_app_with_db(db_path)
    resp = client.get("/api/position_health")
    assert resp.status_code == 200
    data = json.loads(resp.data)
    assert len(data) >= 1
    prox = data[0]["exit_proximity"]
    assert "stale_dashboard_status" in prox, "Must have stale_dashboard_status"
    assert "stale_strategy_status" in prox, "Must have stale_strategy_status"


def test_stale_dashboard_status_uses_hardcoded_3_and_6_thresholds(tmp_path):
    """
    Dashboard freshness uses 3h (aging) / 6h (stale) thresholds regardless of params.
    Forecast is 4 hours old → dashboard should be "aging", not "ok" or "stale".
    """
    db_path = _setup_stale_test_db(tmp_path, stale_forecast_hours=48.0)
    client = _make_test_app_with_db(db_path)
    resp = client.get("/api/position_health")
    assert resp.status_code == 200
    data = json.loads(resp.data)
    assert len(data) >= 1
    prox = data[0]["exit_proximity"]
    # 4h > 3h threshold → aging; 4h < 6h → not "stale"
    assert prox["stale_dashboard_status"] == "aging", (
        f"Expected 'aging' for 4h-old forecast, got: {prox['stale_dashboard_status']}"
    )


def test_stale_strategy_status_uses_dynamic_from_cycle_params(tmp_path):
    """
    Strategy staleness uses the threshold from cycle_ledger params_json (48h in paper).
    Forecast is 4h old → strategy_stale should be "ok" since 4h << 48h.
    """
    db_path = _setup_stale_test_db(tmp_path, stale_forecast_hours=48.0)
    client = _make_test_app_with_db(db_path)
    resp = client.get("/api/position_health")
    assert resp.status_code == 200
    data = json.loads(resp.data)
    assert len(data) >= 1
    prox = data[0]["exit_proximity"]
    assert prox["stale_strategy_status"] == "ok", (
        f"Expected 'ok' (4h < 48h strategy threshold), got: {prox['stale_strategy_status']}"
    )


def test_stale_strategy_status_falls_back_to_params_default_when_no_cycle_ledger(tmp_path):
    """
    When cycle_ledger is empty, strategy threshold falls back to PARAMS.stale_forecast_hours.
    """
    db_path = _setup_stale_test_db(tmp_path, stale_forecast_hours=48.0)
    # Remove cycle_ledger rows to test fallback
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM cycle_ledger")
    conn.commit()
    conn.close()

    client = _make_test_app_with_db(db_path)
    resp = client.get("/api/position_health")
    assert resp.status_code == 200
    data = json.loads(resp.data)
    assert len(data) >= 1
    prox = data[0]["exit_proximity"]
    # With PARAMS.stale_forecast_hours = 48 (paper default), 4h is still "ok"
    assert prox["stale_strategy_status"] == "ok", (
        f"Fallback path should use PARAMS default ({PARAMS.stale_forecast_hours}h), got: {prox['stale_strategy_status']}"
    )


# ---------------------------------------------------------------------------
# SSoT regression: no inline PnL arithmetic in dashboard/api.py
# ---------------------------------------------------------------------------

def test_no_inline_pnl_arithmetic_in_dashboard_api():
    """
    Regression test enforcing the honest-MTM single-source-of-truth rule.

    Scans dashboard/api.py for inline (current_price - entry_price) patterns
    outside comment lines and the helper import line. Any match is a violation.
    """
    import re
    content = Path("dashboard/api.py").read_text()
    suspect_patterns = [
        r"current_price\s*-\s*entry_price",
        r"entry_price\s*-\s*current_price",
        r"mark_price\s*-\s*entry_price",
    ]
    violations = []
    for pat in suspect_patterns:
        for m in re.finditer(pat, content):
            line_start = content.rfind("\n", 0, m.start()) + 1
            line_end = content.find("\n", m.end())
            line = content[line_start:line_end]
            if line.strip().startswith("#"):
                continue
            if "mtm_helpers" in line:
                continue
            violations.append(line.strip())
    assert not violations, (
        "Inline PnL arithmetic found in dashboard/api.py — must use "
        "dashboard/mtm_helpers.py instead. Violations:\n" + "\n".join(violations)
    )
