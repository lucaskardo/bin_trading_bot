"""Tests for scripts/morning_report.py enhancements (Phase 7)."""
import io
import sys
import pytest
from tests.helpers.factories import make_db, make_position, make_forecast


@pytest.fixture
def conn(tmp_path):
    return make_db(tmp_path)


def _run_report(db_path: str) -> str:
    """Run morning report and capture output, returning the printed text."""
    import scripts.morning_report as mr
    captured = io.StringIO()
    old_stdout = sys.stdout
    sys.stdout = captured
    try:
        # Don't call sys.exit on issues
        try:
            mr.run_report(str(db_path))
        except SystemExit:
            pass
    finally:
        sys.stdout = old_stdout
    return captured.getvalue()


def test_trust_split_section_present(conn, tmp_path):
    """Trust split section should appear in report output."""
    make_position(conn, source_env="paper", status="WON")
    make_position(conn, source_env="backtest", status="WON")
    conn.close()

    output = _run_report(tmp_path / "test.db")
    assert "Trust Split" in output or "LANE 3" in output, "Trust split section missing"
    assert "paper+live" in output.lower() or "paper" in output.lower()


def test_lead_bucket_readiness_section_present(conn, tmp_path):
    """Lead-bucket readiness section should appear in report output."""
    conn.close()
    output = _run_report(tmp_path / "test.db")
    assert "Lead-Bucket" in output or "LANE 4" in output, "Lead-bucket section missing"


def test_lead_bucket_flags_sparse_buckets(conn, tmp_path):
    """When short/medium buckets have < 20 residuals, should flag them."""
    # Add 5 residuals for "short" bucket (below threshold)
    for i in range(5):
        fc_id = make_forecast(conn, city="NYC", target_date=f"2026-05-{i+1:02d}",
                              source_env="paper")
        conn.execute(
            """INSERT OR IGNORE INTO forecast_residuals
               (forecast_id, city, target_date, model_name, lead_bucket, season,
                predicted_f, actual_f, residual_f, abs_residual_f, consensus_f, recorded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (fc_id, "NYC", f"2026-05-{i+1:02d}", "GFS", "short", "MAM",
             75.0, 76.0, -1.0, 1.0, 75.0, "2026-05-01T00:00:00+00:00")
        )
    conn.commit()
    conn.close()

    output = _run_report(tmp_path / "test.db")
    # short bucket should be flagged since 5 < 20
    assert "short" in output.lower()
    # Should show "sparse" or "not trusted" for short
    assert ("sparse" in output.lower() or "not trusted" in output.lower())


def test_fresh_row_lineage_section_present(conn, tmp_path):
    """Fresh-row lineage section should appear in report output."""
    conn.close()
    output = _run_report(tmp_path / "test.db")
    assert "Fresh-Row" in output or "LANE 5" in output or "Lineage" in output


def test_edge_vs_settlement_section_present(conn, tmp_path):
    """Edge-vs-settlement section should appear."""
    conn.close()
    output = _run_report(tmp_path / "test.db")
    assert "Settlement" in output or "LANE 6" in output


def test_report_shows_backtest_trust_split(conn, tmp_path):
    """Report should distinguish paper/live vs backtest positions."""
    # Add paper and backtest positions
    make_position(conn, source_env="paper", status="WON", realized_pnl=0.5)
    make_position(conn, source_env="paper", status="WON", realized_pnl=0.5)
    make_position(conn, source_env="backtest", status="WON", realized_pnl=0.5)
    conn.close()

    output = _run_report(tmp_path / "test.db")
    # Should show backtest count in trust split
    assert "backtest" in output.lower()
