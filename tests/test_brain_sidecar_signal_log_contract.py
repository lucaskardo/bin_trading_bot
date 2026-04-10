from __future__ import annotations

from pathlib import Path


def test_sidecar_orders_are_logged_inside_opportunity_layer():
    src = Path("strategy_router/brain.py").read_text(encoding="utf-8")

    main_log = src.find('_write_signal_log(self.conn, self._cycle_number, orders)')
    opp_start = src.find('Step 5.5: Opportunity Discovery Layer')
    sidecar_orders = src.find('orders.extend(_sidecar_orders)')
    sidecar_log = src.find('_write_signal_log(self.conn, self._cycle_number, _sidecar_orders)')
    commit_after_opp = src.find('self.conn.commit()', opp_start)

    assert main_log != -1, "main signal_log write missing"
    assert opp_start != -1, "opportunity layer marker missing"
    assert sidecar_orders != -1, "sidecar orders append missing"
    assert sidecar_log != -1, "sidecar signal_log write missing"
    assert commit_after_opp != -1, "opportunity-layer commit missing"

    # Historical bug: main signal_log write happened before opportunity layer.
    assert main_log < opp_start

    # Required fix: sidecar orders must be logged after they exist and before commit.
    assert sidecar_orders < sidecar_log < commit_after_opp
