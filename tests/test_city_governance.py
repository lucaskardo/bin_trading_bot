"""Tests for shared/city_governance.py."""

from datetime import date
from unittest.mock import patch

from shared.city_governance import (
    excluded_cities, model_exclusions, pending_reviews, EXCLUSIONS
)


def test_seo_excluded():
    """SEO must be in excluded_cities (review_after is in the future)."""
    cities = excluded_cities()
    assert "SEO" in cities


def test_la_ecmwf_excluded():
    """LA ecmwf_ifs025 must be in model_exclusions for LA."""
    models = model_exclusions("LA")
    assert "ecmwf_ifs025" in models


def test_pending_reviews_empty_when_fresh():
    """pending_reviews() must be empty when review dates are all in the future."""
    # Patch date.today() to a date well before all review_after dates
    with patch("shared.city_governance.date") as mock_date:
        mock_date.today.return_value = date(2026, 4, 5)
        mock_date.side_effect = lambda *a, **kw: date(*a, **kw)
        overdue = pending_reviews()
    assert overdue == []


def test_pending_reviews_all_when_past_deadline():
    """All exclusions appear in pending_reviews when today is past all review dates."""
    with patch("shared.city_governance.date") as mock_date:
        mock_date.today.return_value = date(2026, 12, 1)
        mock_date.side_effect = lambda *a, **kw: date(*a, **kw)
        overdue = pending_reviews()
    assert len(overdue) == len(EXCLUSIONS)


def test_excluded_cities_returns_set():
    cities = excluded_cities()
    assert isinstance(cities, set)


def test_model_exclusions_unknown_city():
    """Cities with no model exclusions return empty set."""
    models = model_exclusions("NYC")
    assert models == set()
