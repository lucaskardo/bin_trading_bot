"""Canonical trusted-source SQL fragments.

Production decision queries must exclude source_env='backtest'.
Import these helpers instead of writing inline filter strings.

Usage:
    from shared.trust import TRUSTED_FORECAST_FILTER
    query = f"... WHERE ... AND {TRUSTED_FORECAST_FILTER}"
"""

# Production: paper, live, and legacy NULL (pre-tagging era)
TRUSTED_FORECAST_FILTER = (
    "(f.source_env IN ('paper', 'live') OR f.source_env IS NULL)"
)


def trusted_source_clause(table_alias: str = "f") -> str:
    """WHERE clause fragment for trusted sources on any table."""
    prefix = f"{table_alias}." if table_alias else ""
    return f"({prefix}source_env IN ('paper', 'live') OR {prefix}source_env IS NULL)"


# Research scripts use this to include all data explicitly:
RESEARCH_FILTER = "1=1"
