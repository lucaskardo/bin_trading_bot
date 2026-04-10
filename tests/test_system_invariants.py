"""System invariants — protect hardening guarantees against future regression."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


def test_ist_ank_not_in_core():
    """IST/ANK must not be in CORE_CITIES or cluster definitions."""
    from strategies.value_entry import CORE_CITIES
    assert "IST" not in CORE_CITIES
    assert "ANK" not in CORE_CITIES
    from shared.params import Params
    europe = Params().clusters.get("europe", [])
    assert "IST" not in europe
    assert "ANK" not in europe


def test_trust_helper_exists():
    """shared/trust.py must exist with expected exports."""
    from shared.trust import TRUSTED_FORECAST_FILTER, trusted_source_clause
    assert "paper" in TRUSTED_FORECAST_FILTER
    assert "live" in TRUSTED_FORECAST_FILTER


def test_bankroll_floor_in_params():
    """Params must have min_bankroll_floor > 0."""
    from shared.params import Params
    assert hasattr(Params(), "min_bankroll_floor")
    assert Params().min_bankroll_floor > 0


def test_adaptive_flags_off():
    """Conformal and contextual flags must remain OFF in defaults."""
    from shared.params import Params
    p = Params()
    assert p.use_conformal_overlay is False
    assert p.use_contextual_weights is False


def test_slippage_is_depth_proportional():
    """PaperExecutor slippage must increase with size/depth ratio."""
    from execution.exchange_executor import PaperExecutor
    pe = PaperExecutor()
    small_in_deep = pe.place_order("T", "YES", 10.0, 0.50, depth_usd=1000.0)
    large_in_thin = pe.place_order("T", "YES", 100.0, 0.50, depth_usd=50.0)
    assert large_in_thin["fill_price"] > small_in_deep["fill_price"]


def test_forecaster_has_source_env_filters():
    """core/forecaster.py must filter by source_env in forecast queries."""
    source = open("core/forecaster.py").read()
    join_count = source.count("JOIN settlement_cache")
    filter_count = source.count("source_env")
    assert filter_count >= join_count, (
        f"forecaster.py has {join_count} settlement joins but only "
        f"{filter_count} source_env refs — possible contamination gap"
    )


def test_la_ecmwf_excluded():
    """LA ECMWF must be in hardcoded exclusions."""
    source = open("core/forecaster.py").read()
    assert '"LA"' in source and "ecmwf_ifs025" in source
