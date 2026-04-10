"""Phase 1 tests: paper params profile in run_once + expanded autoresearch space.

Verifies:
1. main.PAPER_PARAMS_OVERRIDES has eff_price_min=0.05 (not 0.30)
2. main.PAPER_PARAMS_OVERRIDES has max_positions_per_city=8 (not 3)
3. Applying paper overrides to Params() gives eff_price_min=0.05
4. Default (live) Params().eff_price_min is still 0.30 (no regression)
5. _SEARCH_SPACE contains "eff_price_min" and "max_spread"
"""

import sys
import dataclasses
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


class TestPaperParamsProfile:

    def test_paper_overrides_has_eff_price_min(self):
        """PAPER_PARAMS_OVERRIDES must set eff_price_min to 0.15 (quality-over-quantity)."""
        from main import PAPER_PARAMS_OVERRIDES
        assert PAPER_PARAMS_OVERRIDES["eff_price_min"] == 0.15, (
            f"Expected eff_price_min=0.15, got {PAPER_PARAMS_OVERRIDES.get('eff_price_min')}"
        )

    def test_paper_overrides_has_max_positions_per_city(self):
        """PAPER_PARAMS_OVERRIDES must set max_positions_per_city to 5 (conservative)."""
        from main import PAPER_PARAMS_OVERRIDES
        assert PAPER_PARAMS_OVERRIDES["max_positions_per_city"] == 5, (
            f"Expected max_positions_per_city=5, got {PAPER_PARAMS_OVERRIDES.get('max_positions_per_city')}"
        )

    def test_applying_paper_overrides_gives_expected_params(self):
        """dataclasses.replace(Params(), **PAPER_PARAMS_OVERRIDES) should yield paper values."""
        from shared.params import Params
        from main import PAPER_PARAMS_OVERRIDES

        paper_params = dataclasses.replace(Params(), **PAPER_PARAMS_OVERRIDES)
        assert paper_params.eff_price_min == 0.15
        assert paper_params.max_positions_per_city == 5

    def test_live_params_unchanged(self):
        """Default Params() must still have live-mode values — no regression."""
        from shared.params import Params
        p = Params()
        assert p.eff_price_min == 0.30, "Live eff_price_min must stay 0.30"
        assert p.max_positions_per_city == 3, "Live max_positions_per_city must stay 3"
        assert p.max_spread == 0.15, "Live max_spread must stay 0.15"
        assert p.round_trip_safety_factor == 1.5, "Live round_trip_safety_factor must stay 1.5"


class TestAutoresearchExpanded:

    def test_search_space_has_eff_price_min(self):
        """_SEARCH_SPACE must contain eff_price_min after expansion."""
        from research.autoresearch import _SEARCH_SPACE
        assert "eff_price_min" in _SEARCH_SPACE, (
            f"eff_price_min missing from _SEARCH_SPACE: {list(_SEARCH_SPACE.keys())}"
        )

    def test_search_space_has_max_spread(self):
        """_SEARCH_SPACE must contain max_spread after expansion."""
        from research.autoresearch import _SEARCH_SPACE
        assert "max_spread" in _SEARCH_SPACE, (
            f"max_spread missing from _SEARCH_SPACE: {list(_SEARCH_SPACE.keys())}"
        )

    def test_search_space_has_near_settlement_edge(self):
        """_SEARCH_SPACE must contain near_settlement_edge after expansion."""
        from research.autoresearch import _SEARCH_SPACE
        assert "near_settlement_edge" in _SEARCH_SPACE, (
            f"near_settlement_edge missing from _SEARCH_SPACE"
        )

    def test_search_space_has_at_least_16_params(self):
        """_SEARCH_SPACE must grow to >= 16 entries after expansion."""
        from research.autoresearch import _SEARCH_SPACE
        assert len(_SEARCH_SPACE) >= 16, (
            f"Expected >= 16 entries, got {len(_SEARCH_SPACE)}: {list(_SEARCH_SPACE.keys())}"
        )

    def test_combo_proposals_include_eff_price_pair(self):
        """_COMBO_PROPOSALS must include [eff_price_min, eff_price_max] combo."""
        from research.autoresearch import _COMBO_PROPOSALS
        has_eff_price_combo = any(
            set(combo) == {"eff_price_min", "eff_price_max"}
            for combo in _COMBO_PROPOSALS
        )
        assert has_eff_price_combo, (
            f"Missing [eff_price_min, eff_price_max] combo in _COMBO_PROPOSALS: {_COMBO_PROPOSALS}"
        )
