"""City/model governance — disciplined temporary exclusions.

Each exclusion has rationale, evidence date, and review deadline.
"""
from datetime import date

EXCLUSIONS = [
    {
        "city": "SEO", "scope": "city", "model": None,
        "rationale": "GFS MAE 4.59°F (2.6× avg), walk-forward confirmed",
        "added": date(2026, 4, 2), "review_after": date(2026, 5, 15),
    },
    {
        "city": "LA", "scope": "model", "model": "ecmwf_ifs025",
        "rationale": "ECMWF MAE 7.31°F (5.2× avg)",
        "added": date(2026, 4, 4), "review_after": date(2026, 5, 15),
    },
]


def excluded_cities() -> set[str]:
    """Cities excluded from all trading."""
    return {e["city"] for e in EXCLUSIONS
            if e["scope"] == "city" and e["review_after"] > date.today()}


def model_exclusions(city: str) -> set[str]:
    """Models excluded for a specific city."""
    return {e["model"] for e in EXCLUSIONS
            if e.get("city") == city and e["scope"] == "model"
            and e["review_after"] > date.today() and e["model"]}


def pending_reviews() -> list[dict]:
    """Exclusions past their review date."""
    return [e for e in EXCLUSIONS if e["review_after"] <= date.today()]
