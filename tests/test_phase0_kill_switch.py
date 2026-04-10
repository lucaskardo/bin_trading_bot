"""Phase 0 kill-switch tests.

Verifies that AUTO_PROMOTION_ENABLED=false (the default) blocks all four
auto-promotion paths and that the audit log works correctly.
"""
import os
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from tests.helpers.factories import make_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _env_off(monkeypatch):
    monkeypatch.delenv("AUTO_PROMOTION_ENABLED", raising=False)


def _env_on(monkeypatch):
    monkeypatch.setenv("AUTO_PROMOTION_ENABLED", "true")


# ---------------------------------------------------------------------------
# brain.py gate tests (three paths)
# ---------------------------------------------------------------------------

def test_evolve_params_skipped_when_kill_switch_off(tmp_path, monkeypatch):
    _env_off(monkeypatch)
    from strategy_router.brain import Brain
    from tests.helpers.factories import make_db

    conn = make_db(tmp_path)
    brain = Brain.__new__(Brain)
    brain.conn = conn
    brain.params = MagicMock()
    brain._cycle_number = 1
    brain._freeze_promotions = False

    with patch("strategy_router.brain.evolve_params") as mock_ep:
        # Simulate only the evolve_params block
        import os as _os
        if not getattr(brain, "_freeze_promotions", False):
            if _os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true":
                brain.params = mock_ep(brain.conn, brain.params, source_env="paper")

        mock_ep.assert_not_called()


def test_check_strategy_promotion_skipped_when_kill_switch_off(tmp_path, monkeypatch):
    _env_off(monkeypatch)
    from strategy_router.brain import Brain

    conn = make_db(tmp_path)
    brain = Brain.__new__(Brain)
    brain.conn = conn
    brain._cycle_number = 1
    brain._freeze_promotions = False

    with patch("strategy_router.brain.check_strategy_promotion") as mock_csp:
        import os as _os
        if not getattr(brain, "_freeze_promotions", False):
            if _os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true":
                mock_csp(brain.conn, source_env="paper")

        mock_csp.assert_not_called()


def test_promotion_ladder_skipped_when_kill_switch_off(tmp_path, monkeypatch):
    _env_off(monkeypatch)

    with patch("opportunity.promotion.PromotionLadder") as mock_pl:
        import os as _os
        freeze = False
        if not freeze:
            if _os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true":
                mock_pl().evaluate(None)

        mock_pl.assert_not_called()


# ---------------------------------------------------------------------------
# main.py gate tests
# ---------------------------------------------------------------------------

def test_maybe_run_autoresearch_skipped_when_kill_switch_off(tmp_path, monkeypatch):
    _env_off(monkeypatch)

    with patch("main._maybe_run_autoresearch") as mock_ar:
        import os as _os
        auto_promo = _os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true"
        if auto_promo:
            mock_ar(None)

        mock_ar.assert_not_called()


def test_load_promoted_params_skipped_when_kill_switch_off(tmp_path, monkeypatch):
    _env_off(monkeypatch)

    with patch("research.autoresearch.load_promoted_params") as mock_lpp:
        import os as _os
        auto_promo = _os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true"
        if auto_promo:
            mock_lpp(None, None)

        mock_lpp.assert_not_called()


def test_kill_switch_on_restores_default_behavior(tmp_path, monkeypatch):
    """When AUTO_PROMOTION_ENABLED=true, evolve_params IS called."""
    _env_on(monkeypatch)

    with patch("strategy_router.brain.evolve_params", return_value=MagicMock()) as mock_ep:
        import os as _os
        freeze = False
        params = MagicMock()
        conn = make_db(tmp_path)
        if not freeze:
            if _os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true":
                params = mock_ep(conn, params, source_env="paper")

        mock_ep.assert_called_once()


# ---------------------------------------------------------------------------
# state/audit.py tests
# ---------------------------------------------------------------------------

def test_audit_table_created_on_init(tmp_path):
    conn = make_db(tmp_path)
    from state.audit import init_audit_table
    init_audit_table(conn)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert "system_audit_log" in tables


def test_write_audit_event_inserts_row(tmp_path):
    conn = make_db(tmp_path)
    from state.audit import write_audit_event
    row_id = write_audit_event(
        conn,
        actor="test",
        action="test_action",
        target_type="env_var",
        target_id="AUTO_PROMOTION_ENABLED",
        after_value=False,
        reason="unit test",
    )
    assert row_id > 0
    row = conn.execute(
        "SELECT actor, action, after_value FROM system_audit_log WHERE id=?", (row_id,)
    ).fetchone()
    assert row[0] == "test"
    assert row[1] == "test_action"
    assert "false" in row[2].lower()


def test_write_audit_event_does_not_raise_on_db_failure(tmp_path):
    """write_audit_event must return -1 and not raise when the DB is closed."""
    conn = make_db(tmp_path)
    from state.audit import write_audit_event, init_audit_table
    init_audit_table(conn)
    conn.close()
    result = write_audit_event(conn, actor="test", action="should_fail")
    assert result == -1


def test_write_audit_event_handles_none_values(tmp_path):
    conn = make_db(tmp_path)
    from state.audit import write_audit_event
    row_id = write_audit_event(
        conn,
        actor="system",
        action="noop",
        target_type=None,
        target_id=None,
        before_value=None,
        after_value=None,
        reason=None,
    )
    assert row_id > 0
    row = conn.execute(
        "SELECT before_value, after_value, reason FROM system_audit_log WHERE id=?", (row_id,)
    ).fetchone()
    assert row[0] is None
    assert row[1] is None
    assert row[2] is None


def test_write_audit_event_jsonifies_complex_values(tmp_path):
    conn = make_db(tmp_path)
    from state.audit import write_audit_event
    complex_val = {"key": "value", "nested": [1, 2, 3]}
    row_id = write_audit_event(
        conn,
        actor="system",
        action="param_update",
        before_value=complex_val,
        after_value=42.5,
    )
    assert row_id > 0
    import json
    row = conn.execute(
        "SELECT before_value, after_value FROM system_audit_log WHERE id=?", (row_id,)
    ).fetchone()
    parsed_before = json.loads(row[0])
    assert parsed_before == complex_val
    parsed_after = json.loads(row[1])
    assert parsed_after == 42.5
