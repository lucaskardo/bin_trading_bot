"""Tests for shared/trust.py canonical trusted-source helpers."""

from shared.trust import TRUSTED_FORECAST_FILTER, RESEARCH_FILTER, trusted_source_clause


def test_filter_contains_paper_live():
    assert "paper" in TRUSTED_FORECAST_FILTER
    assert "live" in TRUSTED_FORECAST_FILTER


def test_filter_allows_null():
    assert "IS NULL" in TRUSTED_FORECAST_FILTER


def test_clause_with_alias():
    clause = trusted_source_clause("p")
    assert clause.startswith("(p.source_env")
    assert "paper" in clause
    assert "live" in clause
    assert "IS NULL" in clause


def test_clause_default_alias():
    clause = trusted_source_clause()
    assert "(f.source_env" in clause


def test_clause_no_alias():
    clause = trusted_source_clause("")
    assert "source_env IN" in clause
    assert "f." not in clause


def test_research_filter_permissive():
    assert RESEARCH_FILTER == "1=1"
