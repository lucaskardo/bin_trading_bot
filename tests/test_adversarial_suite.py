"""Pytest wrapper: verifies all 10 adversarial chaos scenarios pass."""
import pytest
from scripts.adversarial_test import TESTS


@pytest.mark.parametrize("name,fn", TESTS, ids=[t[0] for t in TESTS])
def test_adversarial_scenario(name, fn):
    """Each scenario must pass against a fresh scratch DB."""
    fn(source_db=None)
