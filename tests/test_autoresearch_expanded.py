"""Tests for Phase 5: Autoresearch fuel expansion.

Verifies:
1. _SEARCH_SPACE has >= 11 parameters
2. _maybe_run_autoresearch fires at 5 settlements (was 10)
3. Candidate improving Brier but worsening PnL is NOT promoted
"""

import sys
import json
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


class TestSearchSpaceExpanded:
    def test_search_space_has_at_least_11_params(self):
        """_SEARCH_SPACE must have >= 11 parameters after expansion."""
        from research.autoresearch import _SEARCH_SPACE
        assert len(_SEARCH_SPACE) >= 11, (
            f"Expected _SEARCH_SPACE to have >= 11 entries, got {len(_SEARCH_SPACE)}: "
            f"{list(_SEARCH_SPACE.keys())}"
        )

    def test_required_params_present(self):
        """All required parameter names must be in _SEARCH_SPACE."""
        from research.autoresearch import _SEARCH_SPACE
        required = {
            "base_std_f", "temp_scaling_T", "min_executable_edge",
            "bracket_distance_min_f", "max_kelly_fraction",
            # stale_forecast_hours removed — operational, not strategic (do not evolve)
            "min_depth_usd",
            "slippage_buffer_cents", "max_position_usd",
            "max_cluster_exposure_pct", "anomaly_z_threshold",
        }
        missing = required - set(_SEARCH_SPACE.keys())
        assert not missing, f"Missing params in _SEARCH_SPACE: {missing}"


class TestAutoresearchTrigger:

    def test_trigger_fires_at_5_settlements(self, tmp_path):
        """_maybe_run_autoresearch must call run_autoresearch when n_new >= 5 AND >= 50 settled trades."""
        import sys
        sys.path.insert(0, str(Path(__file__).parent))
        from helpers.factories import make_position, make_settlement
        from state.db import init_db

        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        # Seed 50 settled positions to satisfy the optimization safety gate
        for i in range(50):
            make_position(conn, target_date=f"2026-01-{(i % 28) + 1:02d}",
                          status="WON", realized_pnl=20.0, source_env="paper")

        # Seed 5 recent settlements (should trigger)
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        for i in range(5):
            conn.execute(
                "INSERT INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at) "
                "VALUES (?, ?, 72.0, 'KNYC', ?)",
                ("NYC", f"2026-04-{i+10:02d}", now),
            )
        conn.commit()

        run_called = []

        import main as _main_mod
        with patch.object(_main_mod, "run_autoresearch", side_effect=lambda: run_called.append(1)):
            _main_mod._maybe_run_autoresearch(conn)

        assert len(run_called) >= 1, (
            "run_autoresearch should be called when n_new=5 and >= 50 settled trades"
        )

    def test_trigger_blocked_below_50_settled(self, tmp_path):
        """_maybe_run_autoresearch must NOT fire when fewer than 50 settled trades exist."""
        import sys
        sys.path.insert(0, str(Path(__file__).parent))
        from helpers.factories import make_position, make_settlement
        from state.db import init_db

        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        # Only 10 settled positions — below the 50-trade gate
        for i in range(10):
            make_position(conn, target_date=f"2026-01-{i+1:02d}",
                          status="WON", realized_pnl=20.0, source_env="paper")

        # Seed plenty of settlements
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        for i in range(10):
            conn.execute(
                "INSERT INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at) "
                "VALUES (?, ?, 72.0, 'KNYC', ?)",
                ("NYC", f"2026-04-{i+10:02d}", now),
            )
        conn.commit()

        run_called = []

        import main as _main_mod
        with patch.object(_main_mod, "run_autoresearch", side_effect=lambda: run_called.append(1)):
            _main_mod._maybe_run_autoresearch(conn)

        assert len(run_called) == 0, "run_autoresearch must be blocked until 50+ settled trades"

    def test_trigger_does_not_fire_at_4_settlements(self, tmp_path):
        """_maybe_run_autoresearch must NOT fire when only 4 new settlements."""
        from state.db import init_db

        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        for i in range(4):
            conn.execute(
                "INSERT INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at) "
                "VALUES (?, ?, 72.0, 'KNYC', ?)",
                (f"NYC", f"2026-04-{i+10:02d}", now),
            )
        conn.commit()

        run_called = []

        import main as _main_mod
        with patch.object(_main_mod, "run_autoresearch", side_effect=lambda: run_called.append(1)):
            _main_mod._maybe_run_autoresearch(conn)

        assert len(run_called) == 0, (
            f"run_autoresearch should NOT be called with only 4 settlements, was called {len(run_called)} times"
        )


class TestPnLAwareScoring:

    def _make_trade(self, consensus_f, threshold_f, outcome, size_usd=100.0, entry_price=0.5):
        """Build a minimal trade log entry."""
        return {
            "consensus_f": consensus_f,
            "threshold_f": threshold_f,
            "outcome": outcome,
            "size_usd": size_usd,
            "entry_price": entry_price,
            "fair_value": 0.65 if outcome == 1.0 else 0.35,
        }

    def test_pnl_worsening_candidate_not_promoted(self, tmp_path):
        """A candidate that improves Brier by 10% but worsens PnL must NOT be promoted."""
        from state.db import init_db
        from research.autoresearch import ExperimentRegistry
        from shared.params import PARAMS

        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        registry = ExperimentRegistry(conn=conn, params=PARAMS)

        # Build a trade log where baseline earns money but candidate loses money
        trade_log = [self._make_trade(72.0, 75.0, 1.0) for _ in range(20)]  # mostly wins

        exp_id = registry.propose_experiment()

        # Mock walk_forward_brier: candidate improves Brier but worsens PnL
        call_count = [0]
        def mock_wfb(params_dict, tlog, n_windows=5):
            call_count[0] += 1
            if call_count[0] == 1:
                return 0.22  # baseline Brier
            return 0.198   # candidate Brier (10% improvement)

        # Mock walk_forward_pnl: candidate worsens PnL
        def mock_pnl(params_dict, tlog):
            # Return negative PnL for candidate (second call)
            if call_count[0] > 1:
                return -50.0  # candidate loses money
            return 100.0  # baseline earns money

        with patch("research.autoresearch.walk_forward_brier", side_effect=mock_wfb), \
             patch("research.autoresearch.walk_forward_pnl", side_effect=mock_pnl):
            result = registry.run_experiment(exp_id, trade_log)
            promoted = registry.promote_if_better(exp_id)

        assert not promoted, (
            "Candidate should NOT be promoted when it worsens PnL, "
            f"even with Brier improvement of {result.get('improvement_pct', 0):.1f}%"
        )
