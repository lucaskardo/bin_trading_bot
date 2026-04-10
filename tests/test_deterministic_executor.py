"""Phase 1 tests: deterministic depth-based PaperExecutor."""
import pytest
from execution.exchange_executor import PaperExecutor


def test_deterministic_identical_calls():
    """Same inputs must produce identical results."""
    pe = PaperExecutor()
    r1 = pe.place_order("T", "YES", 100, 0.50, depth_usd=200)
    r2 = pe.place_order("T", "YES", 100, 0.50, depth_usd=200)
    assert r1["fill_price"] == r2["fill_price"]
    assert r1["fill_size_usd"] == r2["fill_size_usd"]
    assert r1["fill_ratio"] == r2["fill_ratio"]
    assert r1["status"] == r2["status"]


def test_full_fill_when_depth_exceeds_size():
    """depth_usd=200, size_usd=100 → fill_ratio=1.0 (full fill)."""
    pe = PaperExecutor()
    r = pe.place_order("T", "YES", 100, 0.50, depth_usd=200)
    assert r["fill_ratio"] == 1.0
    assert r["status"] == "simulated"
    assert r["fill_size_usd"] == pytest.approx(100.0)


def test_partial_fill_when_depth_less_than_size():
    """depth_usd=50, size_usd=100 → fill_ratio=0.5 (depth-limited)."""
    pe = PaperExecutor()
    r = pe.place_order("T", "YES", 100, 0.50, depth_usd=50)
    assert r["fill_ratio"] == pytest.approx(0.5)
    assert r["status"] == "partial"
    assert r["fill_size_usd"] == pytest.approx(50.0)


def test_zero_depth_rejected():
    """depth_usd=0 → rejected."""
    pe = PaperExecutor()
    r = pe.place_order("T", "YES", 100, 0.50, depth_usd=0)
    assert r["status"] == "rejected"
    assert r["fill_ratio"] == 0.0
    assert r["fill_size_usd"] == 0.0


def test_slippage_depth_proportional():
    """Slippage uses depth-proportional model: base_spread + market_impact."""
    pe = PaperExecutor()
    price = 0.50
    size_usd = 100.0
    depth_usd = 200.0
    r = pe.place_order("T", "YES", size_usd, price, depth_usd=depth_usd)
    # base_spread = max(0.005, 0.50 * 0.005) = 0.0025 (but max(0.005, 0.0025) = 0.005)
    # impact_ratio = min(1.0, 100/200) = 0.5; market_impact = 0.5 * 0.02 = 0.01
    # slippage = 0.005 + 0.01 = 0.015
    base_spread = max(0.005, price * 0.005)
    impact_ratio = min(1.0, size_usd / depth_usd)
    expected = base_spread + impact_ratio * 0.02
    assert r["slippage"] == pytest.approx(expected, abs=1e-6)


def test_no_depth_assumes_full_fill():
    """No depth_usd info → assume full fill."""
    pe = PaperExecutor()
    r = pe.place_order("T", "YES", 100, 0.50)
    assert r["fill_ratio"] == 1.0
    assert r["status"] == "simulated"
