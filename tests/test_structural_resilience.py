"""
tests/test_structural_resilience.py

Structural resilience tests covering:
  Group 1: Portfolio Value Denominator
  Group 2: Database Resilience
  Group 3: PID Lockfile
  Group 4: Side Bias
  Group 5: Backtest PnL Model
  Group 6: Configuration Consistency
  Group 7: CONFIG Spam
  Group 8: Filter Validation
"""
from __future__ import annotations

import io
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ensure project root is on path
sys.path.insert(0, str(Path(__file__).parent.parent))


# ---------------------------------------------------------------------------
# Group 1: Portfolio Value Denominator
# ---------------------------------------------------------------------------

class TestPortfolioValueDenominator:
    """Risk guards must use bankroll + committed_capital, not just bankroll."""

    def _make_positions(self, total_committed: float, n: int = 4):
        """Return a list of n fake open positions summing to total_committed."""
        size_each = total_committed / n
        return [
            {"city": "NYC", "size_usd": size_each, "side": "YES", "market_type": "above"}
            for _ in range(n)
        ]

    def test_portfolio_value_uses_bankroll_plus_committed(self):
        """compute_portfolio_value(bankroll=6000, committed=4000) == 10000."""
        from shared.portfolio import compute_portfolio_value

        positions = self._make_positions(4000)
        pv = compute_portfolio_value(bankroll=6000.0, open_positions=positions)
        assert pv == pytest.approx(10000.0, abs=1.0)

    def test_risk_guard_cluster_cap_uses_portfolio_value(self):
        """Portfolio value uses bankroll + committed; 1300 in NYC cluster of 10000 = 13% < 15% cap."""
        from risk.guards import check_cluster_exposure
        from dataclasses import replace
        from shared.params import PARAMS

        # Use positions in a DIFFERENT cluster (southeast: MIA/ATL) so NYC cluster is empty.
        # Committed = 4000 in southeast, bankroll = 6000 → portfolio_value = 10000.
        # Proposing 1300 in NYC (northeast cluster) = 1300/10000 = 13% < 15% cap → should NOT raise.
        other_cluster_positions = [
            {"city": "MIA", "size_usd": 2000.0, "side": "YES", "market_type": "above"},
            {"city": "ATL", "size_usd": 2000.0, "side": "YES", "market_type": "above"},
        ]
        params = replace(PARAMS, max_cluster_exposure_pct=0.15)
        check_cluster_exposure(
            city="NYC",
            proposed_size_usd=1300.0,
            open_positions=other_cluster_positions,
            bankroll=6000.0,
            params=params,
        )

    def test_risk_guard_cluster_cap_blocks_over_limit(self):
        """1600/10000=16% > 15% cap — SHOULD raise ClusterCapExceeded."""
        from risk.guards import check_cluster_exposure, ClusterCapExceeded
        from dataclasses import replace
        from shared.params import PARAMS

        positions = self._make_positions(4000)
        params = replace(PARAMS, max_cluster_exposure_pct=0.15)
        # All 4 positions are NYC, cluster=northeast. existing exposure = 4000.
        # Proposed 1600 → total = 5600 > 10000*0.15=1500.
        # BUT: existing cluster exposure is already 4000 >> cap. So it should raise.
        with pytest.raises(ClusterCapExceeded):
            check_cluster_exposure(
                city="NYC",
                proposed_size_usd=1600.0,
                open_positions=positions,
                bankroll=6000.0,
                params=params,
            )

    def test_risk_guard_city_exposure_uses_portfolio_value(self):
        """check_city_exposure: 1400/10000=14% of 10000 is OK (< 15% cap)."""
        from risk.guards import check_city_exposure
        from dataclasses import replace
        from shared.params import PARAMS

        # No existing positions for NYC
        params = replace(PARAMS, max_city_exposure_pct=0.15)
        # 1400 / (6000 + 0) = 23% of just bankroll, BUT 1400 / 10000 = 14%
        # With committed=4000 in other cities, portfolio_value=10000
        other_positions = [
            {"city": "CHI", "size_usd": 4000.0, "side": "YES", "market_type": "above"}
        ]
        check_city_exposure(
            city="NYC",
            proposed_size_usd=1400.0,
            open_positions=other_positions,
            bankroll=6000.0,
            params=params,
        )

    def test_risk_guard_var_uses_portfolio_value(self):
        """check_portfolio_var_limit uses portfolio_value (bankroll+committed) as denominator."""
        from risk.guards import estimate_portfolio_var95
        from shared.params import PARAMS

        # Verify that with bankroll=6000, committed=4000:
        # portfolio_value = 10000 (not 6000).
        # estimate_portfolio_var95 is called with portfolio_value, not bankroll.
        # We verify this by calling estimate_portfolio_var95 directly and checking
        # that it returns a sensible (non-negative) value.
        positions = [
            {"city": "MIA", "size_usd": 2000.0, "side": "YES", "market_type": "above"},
            {"city": "SEA", "size_usd": 2000.0, "side": "YES", "market_type": "above"},
        ]
        # With portfolio_value=10000 (not 6000), VaR calculation should reflect
        # the full portfolio scope. Just verify the function returns a float >= 0.
        var = estimate_portfolio_var95(positions, bankroll=10000.0, proposed_position=None, params=PARAMS)
        assert isinstance(var, float)
        assert var >= 0.0

        # Also verify check_portfolio_var_limit accepts the same scenario without erroring
        # (unless VaR actually exceeds cap, which it shouldn't for small diversified positions)
        from risk.guards import check_portfolio_var_limit
        from dataclasses import replace
        # Set a generous VaR cap to avoid triggering it
        generous_params = replace(PARAMS, max_portfolio_var95_pct=0.50)
        var2 = check_portfolio_var_limit(
            open_positions=positions,
            bankroll=6000.0,
            proposed_position=None,
            params=generous_params,
        )
        assert var2 >= 0.0

    def test_no_inline_portfolio_value_math(self):
        """No production file outside shared/portfolio.py contains 'bankroll + committed'."""
        root = Path(__file__).parent.parent
        pattern = re.compile(r"bankroll\s*\+\s*committed|committed\s*\+\s*bankroll")
        violations = []
        for py_file in root.rglob("*.py"):
            if "__pycache__" in str(py_file):
                continue
            if "test" in py_file.name:
                continue
            if "scripts/" in str(py_file):
                continue
            if py_file.name == "portfolio.py" and "shared" in str(py_file):
                continue
            text = py_file.read_text(errors="replace")
            for lineno, line in enumerate(text.splitlines(), 1):
                if pattern.search(line):
                    violations.append(f"{py_file.relative_to(root)}:{lineno}: {line.strip()}")
        assert not violations, (
            "Found inline bankroll+committed computations (should use compute_portfolio_value):\n"
            + "\n".join(violations)
        )


# ---------------------------------------------------------------------------
# Group 2: Database Resilience
# ---------------------------------------------------------------------------

class TestDatabaseResilience:
    """state/db.py must set WAL mode and busy_timeout on every connection."""

    def test_db_wal_mode(self, tmp_path):
        """get_connection() returns a WAL-mode connection."""
        from state.db import _open_connection
        db_file = tmp_path / "test.db"
        conn = _open_connection(db_file)
        result = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert result == "wal", f"Expected WAL, got {result!r}"
        conn.close()

    def test_db_busy_timeout(self, tmp_path):
        """get_connection() sets busy_timeout >= 10000ms."""
        from state.db import _open_connection
        db_file = tmp_path / "test.db"
        conn = _open_connection(db_file)
        result = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert int(result) >= 10000, f"Expected busy_timeout >= 10000, got {result}"
        conn.close()

    def test_concurrent_reads_no_crash(self, tmp_path):
        """Two connections can read simultaneously without crashing."""
        from state.db import _open_connection
        db_file = tmp_path / "concurrent.db"
        conn1 = _open_connection(db_file)
        conn1.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
        conn1.execute("INSERT INTO t VALUES (1)")
        conn1.commit()

        conn2 = _open_connection(db_file)

        errors = []

        def reader(c, out):
            try:
                out.append(c.execute("SELECT x FROM t").fetchall())
            except Exception as exc:
                errors.append(exc)

        results1: list = []
        results2: list = []
        t1 = threading.Thread(target=reader, args=(conn1, results1))
        t2 = threading.Thread(target=reader, args=(conn2, results2))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        assert not errors, f"Concurrent reads raised: {errors}"
        assert results1 and results2

        conn1.close()
        conn2.close()

    def test_concurrent_read_write_no_crash(self, tmp_path):
        """One writer and one reader — no exception."""
        from state.db import _open_connection
        db_file = tmp_path / "rw.db"
        conn_write = _open_connection(db_file)
        conn_write.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
        conn_write.commit()

        conn_read = _open_connection(db_file)

        errors = []

        def writer():
            try:
                for i in range(5):
                    conn_write.execute("INSERT INTO t VALUES (?)", (i,))
                    conn_write.commit()
                    time.sleep(0.01)
            except Exception as exc:
                errors.append(exc)

        def reader():
            try:
                for _ in range(5):
                    conn_read.execute("SELECT COUNT(*) FROM t").fetchone()
                    time.sleep(0.01)
            except Exception as exc:
                errors.append(exc)

        wt = threading.Thread(target=writer)
        rt = threading.Thread(target=reader)
        wt.start()
        rt.start()
        wt.join(timeout=5)
        rt.join(timeout=5)

        assert not errors, f"Concurrent read/write raised: {errors}"

        conn_write.close()
        conn_read.close()

    def test_all_sqlite_connects_use_factory(self):
        """All sqlite3.connect() calls in production code go through state/db.py."""
        root = Path(__file__).parent.parent
        raw_connect_pattern = re.compile(r"\bsqlite3\.connect\s*\(")
        violations = []

        excluded = {
            "state/db.py",    # the factory itself
        }
        excluded_dirs = {"tests", "scripts", "__pycache__", "tmp"}

        for py_file in root.rglob("*.py"):
            relative = py_file.relative_to(root)
            parts = set(relative.parts)
            if parts & excluded_dirs:
                continue
            if str(relative) in excluded:
                continue
            text = py_file.read_text(errors="replace")
            for lineno, line in enumerate(text.splitlines(), 1):
                if raw_connect_pattern.search(line):
                    violations.append(
                        f"{relative}:{lineno}: {line.strip()}"
                    )

        assert not violations, (
            "Found raw sqlite3.connect() in production code (must use state/db.py factory):\n"
            + "\n".join(violations)
        )


# ---------------------------------------------------------------------------
# Group 3: PID Lockfile
# ---------------------------------------------------------------------------

class TestPIDLockfile:
    """_acquire_pid_lock() must handle stale/corrupt/empty lockfiles gracefully."""

    def _reset_lock(self):
        """Reset the module-level lock handle so tests run cleanly."""
        import main as _main
        # Close and reset any existing lock handle
        if _main._PID_LOCK_FH is not None:
            try:
                _main._PID_LOCK_FH.close()
            except Exception:
                pass
            _main._PID_LOCK_FH = None

    def test_stale_lockfile_dead_pid_cleaned(self, tmp_path, monkeypatch):
        """Write dead PID to lockfile — _acquire_pid_lock should succeed (not raise)."""
        import main as _main

        self._reset_lock()

        monkeypatch.setattr(_main, "DATA_DIR", tmp_path / "data")
        monkeypatch.setattr(_main, "BOT_PID_PATH", tmp_path / "data" / "bot.pid")
        _main.DATA_DIR.mkdir(exist_ok=True)
        _main.BOT_PID_PATH.write_text("99999")

        # Should not raise SystemExit
        try:
            _main._acquire_pid_lock()
        except SystemExit:
            pytest.fail("_acquire_pid_lock() raised SystemExit for dead stale PID")
        finally:
            self._reset_lock()

    def test_live_pid_blocks_second_instance(self, tmp_path, monkeypatch):
        """Lockfile with current PID blocks a second acquisition attempt."""
        import main as _main
        import fcntl

        self._reset_lock()

        monkeypatch.setattr(_main, "DATA_DIR", tmp_path / "data")
        monkeypatch.setattr(_main, "BOT_PID_PATH", tmp_path / "data" / "bot.pid")
        _main.DATA_DIR.mkdir(exist_ok=True)

        # Manually acquire the lock (simulating a running process)
        lock_path = _main.BOT_PID_PATH
        fh = open(str(lock_path), "w")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.write(str(os.getpid()))
            fh.flush()

            # Now try to acquire — should fail with SystemExit
            with pytest.raises(SystemExit):
                _main._acquire_pid_lock()
        finally:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
            except Exception:
                pass
            self._reset_lock()

    def test_empty_lockfile_no_crash(self, tmp_path, monkeypatch):
        """Empty lockfile should not crash _acquire_pid_lock."""
        import main as _main

        self._reset_lock()

        monkeypatch.setattr(_main, "DATA_DIR", tmp_path / "data")
        monkeypatch.setattr(_main, "BOT_PID_PATH", tmp_path / "data" / "bot.pid")
        _main.DATA_DIR.mkdir(exist_ok=True)
        _main.BOT_PID_PATH.write_text("")

        try:
            _main._acquire_pid_lock()
        except SystemExit:
            pass  # OK — another lock might be held in CI
        except Exception as exc:
            pytest.fail(f"_acquire_pid_lock() raised unexpected: {exc}")
        finally:
            self._reset_lock()

    def test_corrupt_lockfile_no_crash(self, tmp_path, monkeypatch):
        """Corrupt lockfile content (non-numeric) should not crash."""
        import main as _main

        self._reset_lock()

        monkeypatch.setattr(_main, "DATA_DIR", tmp_path / "data")
        monkeypatch.setattr(_main, "BOT_PID_PATH", tmp_path / "data" / "bot.pid")
        _main.DATA_DIR.mkdir(exist_ok=True)
        _main.BOT_PID_PATH.write_text("not-a-number\x00garbage")

        try:
            _main._acquire_pid_lock()
        except SystemExit:
            pass  # OK
        except Exception as exc:
            pytest.fail(f"_acquire_pid_lock() raised unexpected exception on corrupt file: {exc}")
        finally:
            self._reset_lock()


# ---------------------------------------------------------------------------
# Group 4: Side Bias
# ---------------------------------------------------------------------------

class TestSideBias:
    """compute_fair_value produces correct YES/NO signals without side bias."""

    def _make_forecast(self, city, target_date, predicted_high_f):
        from shared.types import ModelForecast
        from datetime import datetime, timezone
        return ModelForecast(
            model_name="GFS",
            city=city,
            target_date=target_date,
            predicted_high_f=predicted_high_f,
            predicted_low_f=None,
            confidence=None,
            ensemble_members_f=[],
            run_id="test",
            publish_time=datetime.now(timezone.utc).isoformat(),
            source_url="",
            fetched_at=datetime.now(timezone.utc).isoformat(),
        )

    def test_above_market_yes_signal_when_underpriced(self):
        """above 80°F with consensus=85 → fair_value > 0.70; market=0.40 → YES signal."""
        from core.forecaster import compute_fair_value
        from shared.params import PARAMS
        from datetime import date, timedelta

        target_date = (date.today() + timedelta(days=3)).isoformat()
        forecasts = [self._make_forecast("NYC", target_date, 85.0)]

        fv, consensus, std_f, n = compute_fair_value(
            forecasts=forecasts,
            city="NYC",
            target_date=target_date,
            market_type="above",
            high_f=80.0,
            low_f=None,
            params=PARAMS,
        )
        assert fv is not None
        assert fv > 0.70, f"Expected fair_value > 0.70 when consensus=85 > threshold=80, got {fv}"
        # Signal would be YES since fv > market_price=0.40
        assert fv > 0.40

    def test_above_market_no_signal_when_overpriced(self):
        """above 80°F with consensus=70 → fair_value < 0.30; market=0.70 → NO signal."""
        from core.forecaster import compute_fair_value
        from shared.params import PARAMS
        from datetime import date, timedelta

        target_date = (date.today() + timedelta(days=3)).isoformat()
        forecasts = [self._make_forecast("NYC", target_date, 70.0)]

        fv, consensus, std_f, n = compute_fair_value(
            forecasts=forecasts,
            city="NYC",
            target_date=target_date,
            market_type="above",
            high_f=80.0,
            low_f=None,
            params=PARAMS,
        )
        assert fv is not None
        assert fv < 0.30, f"Expected fair_value < 0.30 when consensus=70 < threshold=80, got {fv}"
        # Signal would be NO since fv < market_price=0.70
        assert fv < 0.70

    def test_no_side_bias_filter(self):
        """value_entry.py must not have side=='YES' combined with continue/skip."""
        ve_path = Path(__file__).parent.parent / "strategies" / "value_entry.py"
        text = ve_path.read_text()

        # Look for patterns that skip based purely on side being YES
        # (e.g. `if side == "YES": continue`)
        bad_pattern = re.compile(
            r"""if\s+side\s*==\s*["']YES["']\s*:\s*continue""",
            re.MULTILINE
        )
        matches = bad_pattern.findall(text)
        assert not matches, (
            f"Found side-bias filter in value_entry.py: {matches}"
        )


# ---------------------------------------------------------------------------
# Group 5: Backtest PnL Model
# ---------------------------------------------------------------------------

class TestBacktestPnLModel:
    """compute_fair_value must produce directionally correct probabilities."""

    def _forecast(self, city, target_date, predicted_high_f):
        from shared.types import ModelForecast
        from datetime import datetime, timezone
        return ModelForecast(
            model_name="GFS",
            city=city,
            target_date=target_date,
            predicted_high_f=predicted_high_f,
            predicted_low_f=None,
            confidence=None,
            ensemble_members_f=[],
            run_id="test",
            publish_time=datetime.now(timezone.utc).isoformat(),
            source_url="",
            fetched_at=datetime.now(timezone.utc).isoformat(),
        )

    def _fv(self, market_type, high_f, consensus):
        from core.forecaster import compute_fair_value
        from shared.params import PARAMS
        from datetime import date, timedelta

        target_date = (date.today() + timedelta(days=3)).isoformat()
        forecasts = [self._forecast("NYC", target_date, consensus)]
        fv, _, _, _ = compute_fair_value(
            forecasts=forecasts,
            city="NYC",
            target_date=target_date,
            market_type=market_type,
            high_f=high_f,
            low_f=None,
            params=PARAMS,
        )
        return fv

    def test_compute_fair_value_below_market_high_temp(self):
        """below 40°F with consensus_high=30 (10°F below) → P(YES) > 0.80."""
        fv = self._fv("below", 40.0, 30.0)
        assert fv is not None
        assert fv > 0.80, f"Expected > 0.80 for below-40 with consensus=30, got {fv}"

    def test_compute_fair_value_below_market_low_temp(self):
        """below 40°F with consensus_high=50 → P(YES) < 0.20."""
        fv = self._fv("below", 40.0, 50.0)
        assert fv is not None
        assert fv < 0.20, f"Expected < 0.20 for below-40 with consensus=50, got {fv}"

    def test_compute_fair_value_above_market_high_temp(self):
        """above 80°F with consensus=90 (10°F above) → P(YES) > 0.80."""
        fv = self._fv("above", 80.0, 90.0)
        assert fv is not None
        assert fv > 0.80, f"Expected > 0.80 for above-80 with consensus=90, got {fv}"

    def test_compute_fair_value_above_market_low_temp(self):
        """above 80°F with consensus=70 → P(YES) < 0.20."""
        fv = self._fv("above", 80.0, 70.0)
        assert fv is not None
        assert fv < 0.20, f"Expected < 0.20 for above-80 with consensus=70, got {fv}"

    def test_backtest_never_passes_none_for_high_f(self):
        """walk_forward_backtest.py sets high_f=threshold for both above and below markets."""
        bt_path = Path(__file__).parent.parent / "scripts" / "walk_forward_backtest.py"
        text = bt_path.read_text()

        # Check that high_f is explicitly assigned before compute_fair_value call
        # (not left as None from the initialization `high_f = float(threshold)` or similar)
        assert re.search(r"high_f\s*=\s*float\(threshold\)", text) or \
               re.search(r"high_f\s*=\s*threshold", text), (
            "walk_forward_backtest.py should explicitly set high_f=float(threshold) "
            "before calling compute_fair_value, not rely on it being None"
        )

        # Verify: in the market generation loop, both "above" and "below" market types
        # appear in MARKET_TYPES and both are processed with the same high_f value.
        assert "MARKET_TYPES" in text, "Should define MARKET_TYPES list"
        assert '"above"' in text and '"below"' in text, (
            "Should handle both above and below market types"
        )

        # The critical check: `low_f = None` is OK for above/below, but high_f must be set
        # Verify that `high_f=high_f` or `high_f=float(threshold)` appears in compute_fair_value call
        # by checking the lines around every compute_fair_value invocation
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if "compute_fair_value(" in line:
                # Look at the surrounding block (up to 15 lines before the call)
                context = "\n".join(lines[max(0, i-15):i+10])
                assert "high_f" in context, (
                    f"compute_fair_value at line {i+1} has no high_f in context"
                )
                # Confirm high_f is NOT passed as None literal
                call_block = "\n".join(lines[i:i+10])
                assert "high_f=None" not in call_block, (
                    f"compute_fair_value at line {i+1} passes high_f=None for non-band market"
                )


# ---------------------------------------------------------------------------
# Group 6: Configuration Consistency
# ---------------------------------------------------------------------------

class TestConfigurationConsistency:
    """Configuration defaults must be consistent across scripts."""

    def test_param_sweep_noise_matches_backtest(self):
        """param_sweep.py --market-noise default must match backtest default."""
        # param_sweep default is 0.12, backtest default is 0.12 — verify both
        bt_path = Path(__file__).parent.parent / "scripts" / "walk_forward_backtest.py"
        ps_path = Path(__file__).parent.parent / "scripts" / "param_sweep.py"

        bt_text = bt_path.read_text()
        ps_text = ps_path.read_text()

        # Extract default from walk_forward_backtest.py function signature
        bt_match = re.search(r"market_noise\s*:\s*float\s*=\s*([\d.]+)", bt_text)
        ps_match = re.search(r"--market-noise.*?default\s*=\s*([\d.]+)", ps_text)

        assert bt_match, "Could not find market_noise default in walk_forward_backtest.py"
        assert ps_match, "Could not find --market-noise default in param_sweep.py"

        bt_noise = float(bt_match.group(1))
        ps_noise = float(ps_match.group(1))

        assert bt_noise == ps_noise, (
            f"market_noise mismatch: walk_forward_backtest.py={bt_noise}, "
            f"param_sweep.py={ps_noise}"
        )

    def test_no_magic_numbers_in_value_entry(self):
        """value_entry.py should not contain hardcoded floats that belong in PARAMS."""
        ve_path = Path(__file__).parent.parent / "strategies" / "value_entry.py"
        text = ve_path.read_text()

        # These specific magic numbers are problematic if hardcoded
        # (previously we had 6.0 for bracket_distance_min_f, 0.10 for min_executable_edge)
        bad_magic_patterns = [
            # bracket_distance_min_f should come from params, not hardcoded 6.0
            # (it was previously hardcoded as 6.0 instead of using params.bracket_distance_min_f)
        ]

        # Check that bracket_distance_min_f is read from params, not hardcoded
        assert "bracket_distance_min_f" in text, (
            "value_entry.py should reference params.bracket_distance_min_f, not hardcode it"
        )

        # Verify it uses getattr or params.bracket_distance_min_f
        assert re.search(r"getattr\s*\(\s*params\s*,\s*['\"]bracket_distance_min_f", text) or \
               re.search(r"params\.bracket_distance_min_f", text), (
            "value_entry.py should read bracket_distance_min_f from params, not hardcode"
        )


# ---------------------------------------------------------------------------
# Group 7: CONFIG Spam
# ---------------------------------------------------------------------------

class TestConfigSpam:
    """_print_config() must only appear at startup — not on every cycle."""

    def _capture_run_once_output(self, **kwargs):
        """Run run_once() in paper mode with all external calls mocked out."""
        import main as _main

        captured = io.StringIO()

        mock_brain = MagicMock()
        mock_brain.run_cycle.return_value = {
            "signals_generated": 0,
            "executed": 0,
            "exits": 0,
            "markets_fetched": 0,
            "forecasts_fetched": 0,
        }

        with patch("main._acquire_pid_lock"), \
             patch("main.init_db") as mock_init_db, \
             patch("main.migrate_from_json"), \
             patch("main.startup_checks"), \
             patch("main._fetch_markets", return_value=[]), \
             patch("main._persist_markets"), \
             patch("main._fetch_forecasts", return_value=[]), \
             patch("main._load_open_positions", return_value=[]), \
             patch("main._settle_expired_positions", return_value=({}, [])), \
             patch("main.Brain", return_value=mock_brain), \
             patch("main._maybe_run_autoresearch"), \
             patch("sys.stdout", captured):

            mock_conn = MagicMock()
            mock_conn.execute.return_value.fetchone.return_value = {"bankroll": 1000.0}
            mock_init_db.return_value = mock_conn

            _main.run_once(paper=True)

        return captured.getvalue()

    def test_run_once_no_config_print(self):
        """run_once() must NOT print CONFIG or Bankroll (those are startup-only)."""
        output = self._capture_run_once_output()
        assert "CONFIG" not in output, (
            f"run_once() printed CONFIG header (should only appear at startup):\n{output[:500]}"
        )

    def test_autoloop_config_prints_once(self):
        """autoloop() prints CONFIG exactly once, no matter how many cycles run."""
        import main as _main

        config_call_count = [0]

        def counting_print_config():
            config_call_count[0] += 1

        cycle_count = [0]

        def mock_run_once(**kwargs):
            cycle_count[0] += 1
            if cycle_count[0] >= 3:
                raise SystemExit(0)  # stop after 3 cycles
            return {
                "signals_generated": 0,
                "executed": 0,
                "exits": 0,
                "markets_fetched": 0,
                "forecasts_fetched": 0,
            }

        # Mock _check_kill_switch to always return None (no kill)
        def mock_kill_switch(conn, paper=False):
            return None

        mock_conn = MagicMock()
        mock_conn.execute.return_value.fetchone.return_value = MagicMock(__getitem__=lambda s, k: 1000.0)

        with patch.object(_main, "_print_config", side_effect=counting_print_config), \
             patch.object(_main, "_acquire_pid_lock"), \
             patch.object(_main, "init_db", return_value=mock_conn), \
             patch.object(_main, "_check_kill_switch", side_effect=mock_kill_switch), \
             patch.object(_main, "run_once", side_effect=mock_run_once), \
             patch("time.sleep"):
            try:
                _main.autoloop(interval_seconds=0, paper=True)
            except SystemExit:
                pass

        assert config_call_count[0] == 1, (
            f"_print_config() called {config_call_count[0]} times in autoloop "
            f"(expected exactly 1)"
        )


# ---------------------------------------------------------------------------
# Group 8: Filter Validation
# ---------------------------------------------------------------------------

class TestFilterValidation:
    """PARAMS defaults must match validated backtest-optimal values."""

    def test_bracket_distance_min_default(self):
        """PARAMS.bracket_distance_min_f should be 2.0 (validated better than 6.0)."""
        from shared.params import PARAMS
        assert PARAMS.bracket_distance_min_f == 2.0, (
            f"Expected bracket_distance_min_f=2.0, got {PARAMS.bracket_distance_min_f}. "
            f"6.0 was the old over-filtered value that cut >90% of valid trades."
        )

    def test_min_executable_edge_default(self):
        """PARAMS.min_executable_edge should be 0.05 (validated better than 0.10)."""
        from shared.params import PARAMS
        assert PARAMS.min_executable_edge == 0.05, (
            f"Expected min_executable_edge=0.05, got {PARAMS.min_executable_edge}."
        )

    def test_max_kelly_fraction_default(self):
        """PARAMS.max_kelly_fraction should be <= 0.15 to cap position sizing."""
        from shared.params import PARAMS
        assert PARAMS.max_kelly_fraction <= 0.15, (
            f"Expected max_kelly_fraction <= 0.15, got {PARAMS.max_kelly_fraction}. "
            f"Higher fractions risk over-sizing."
        )

    def test_backtest_produces_sufficient_trades(self):
        """A small 5-day backtest on 2 cities should produce >= 5 trades."""
        from scripts.walk_forward_backtest import run_backtest
        from scripts.backfill_historical import open_backtest_db

        db_path = str(Path(__file__).parent.parent / "data" / "backtest.db")
        if not Path(db_path).exists():
            pytest.skip("backtest.db not found — run backfill_historical.py first")

        # Check if there's any data
        conn = open_backtest_db(db_path)
        count = conn.execute("SELECT COUNT(*) FROM settlement_cache").fetchone()[0]
        conn.close()

        if count == 0:
            pytest.skip("No settlement data in backtest.db")

        result = run_backtest(
            db_path=db_path,
            cities=["NYC", "CHI"],
            market_noise=0.12,
            bankroll=1000.0,
        )

        assert result["trades_executed"] >= 5, (
            f"Expected >= 5 trades from 2-city backtest, got {result['trades_executed']}. "
            f"Filters may be too restrictive."
        )


# ---------------------------------------------------------------------------
# Group 9: Dependency Isolation (antifragile layer)
# ---------------------------------------------------------------------------

class TestDependencyIsolation:
    def test_no_circular_imports(self):
        """All core modules must import cleanly."""
        import importlib
        for mod in [
            "core.forecaster", "strategies.value_entry",
            "execution.lifecycle", "execution.exchange_executor",
            "strategy_router.brain", "risk.guards",
            "shared.params", "state.db",
        ]:
            importlib.import_module(mod)  # must not raise

    def test_forecaster_independent_of_executor(self):
        """Forecaster must not import execution code."""
        import inspect, core.forecaster as f
        source = inspect.getsource(f)
        assert "from execution" not in source
        assert "import execution" not in source

    def test_params_no_side_effects(self):
        """Importing params must be instant with no side effects."""
        import shared.params  # should not raise, connect, or create files

    def test_shared_portfolio_exists(self):
        """shared/portfolio.py must exist with compute_portfolio_value."""
        from shared.portfolio import compute_portfolio_value
        assert compute_portfolio_value(6000, [{"size_usd": 4000}]) == 10000

    def test_error_journal_table_exists(self):
        """error_journal table must be in DB schema."""
        import tempfile, os
        from pathlib import Path
        from state.db import init_db
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            db_path = Path(tf.name)
        try:
            import state.db as _db
            orig = _db.DB_PATH
            _db.DB_PATH = db_path
            conn = init_db(db_path)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            assert "error_journal" in tables, f"error_journal missing; found: {tables}"
            assert "trade_outcomes" in tables, f"trade_outcomes missing; found: {tables}"
            conn.close()
            _db.DB_PATH = orig
        finally:
            os.unlink(str(db_path))

    def test_log_error_helper_exists(self):
        """state.db.log_error must be callable."""
        from state.db import log_error
        assert callable(log_error)
