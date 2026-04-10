"""Phase 2 tests: Params.__post_init__ invariants."""
import pytest
from dataclasses import replace
from shared.params import Params


def test_default_params_valid():
    """Default Params() must pass all invariants."""
    p = Params()  # should not raise


def test_bad_eff_price_range_raises():
    """eff_price_min >= eff_price_max should raise ValueError."""
    with pytest.raises(ValueError, match="eff_price"):
        Params(eff_price_min=0.80, eff_price_max=0.30)


def test_bad_exec_price_range_raises():
    """exec_price_min >= exec_price_max should raise ValueError."""
    with pytest.raises(ValueError, match="exec_price"):
        Params(exec_price_min=0.90, exec_price_max=0.10)


def test_paper_overrides_valid():
    """PAPER_PARAMS_OVERRIDES applied via replace(Params(), **overrides) must pass invariants."""
    from main import PAPER_PARAMS_OVERRIDES
    paper = replace(Params(), **PAPER_PARAMS_OVERRIDES)  # should not raise


def test_low_round_trip_safety_factor_raises():
    """round_trip_safety_factor < 0.5 should raise ValueError."""
    with pytest.raises(ValueError, match="round_trip_safety_factor"):
        Params(round_trip_safety_factor=0.1)
