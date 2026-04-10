"""Tests for production_gate richer 4-tuple CheckResult statuses."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.production_gate import _check, CheckResult


def test_insufficient_data_is_non_blocking():
    """INSUFFICIENT_DATA should have passed=True (non-blocking)."""
    result = _check("test check", True, "not enough data", "INSUFFICIENT_DATA")
    name, passed, detail, status = result
    assert passed is True
    assert status == "INSUFFICIENT_DATA"


def test_artifact_is_non_blocking():
    """ARTIFACT_REVIEW should not count as FAIL."""
    result = _check("test check", True, "backfill artifact", "ARTIFACT_REVIEW")
    name, passed, detail, status = result
    assert passed is True
    assert status == "ARTIFACT_REVIEW"
    # Confirm it would NOT appear in a fails list
    fails = [n for n, _, _, s in [result] if s == "FAIL"]
    assert len(fails) == 0


def test_real_fail_blocks():
    """FAIL status must count as a blocking failure."""
    result = _check("failing check", False, "something broken")
    name, passed, detail, status = result
    assert passed is False
    assert status == "FAIL"
    fails = [n for n, _, _, s in [result] if s == "FAIL"]
    assert len(fails) == 1
    assert fails[0] == "failing check"


def test_pass_status_set_automatically():
    """_check with no explicit status and passed=True should set PASS."""
    result = _check("passing check", True, "all good")
    _, _, _, status = result
    assert status == "PASS"


def test_4tuple_unpacking():
    """CheckResult must be a 4-tuple (name, passed, detail, status)."""
    result: CheckResult = _check("my check", True, "detail text", "PASS")
    assert len(result) == 4
    name, passed, detail, status = result
    assert name == "my check"
    assert passed is True
    assert detail == "detail text"
    assert status == "PASS"


def test_not_applicable_status():
    """NOT_APPLICABLE should be non-blocking."""
    result = _check("n/a check", True, "not relevant", "NOT_APPLICABLE")
    _, passed, _, status = result
    assert passed is True
    assert status == "NOT_APPLICABLE"
