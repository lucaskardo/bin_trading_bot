"""
Conformal prediction width overlay.

SAFETY RULES:
- std_f = max(std_f, conformal_std) — WIDEN ONLY, never narrow
- Fixed alpha=0.10 — no online updates
- Never subtracts temperatures from probabilities
- If conformal fails, std_f is UNCHANGED
"""

_MATURITY_BUCKETS = ("short", "medium", "long")  # buckets that must be mature before enabling


def check_conformal_maturity(conn, min_per_bucket: int = 20) -> bool:
    """
    Return True if short AND medium lead buckets each have >= min_per_bucket residuals.

    When True, conformal overlay is ready to be promoted from shadow to active.
    Falls back to False on any error.
    """
    try:
        for bucket in _MATURITY_BUCKETS:
            row = conn.execute(
                "SELECT COUNT(*) FROM forecast_residuals WHERE lead_bucket=?",
                (bucket,),
            ).fetchone()
            if row is None or row[0] < min_per_bucket:
                return False
        return True
    except Exception:
        return False


class ConformalPredictor:
    def __init__(self, alpha: float = 0.10, min_residuals: int = 20):
        self.alpha = alpha          # FIXED. No online updates.
        self.min_residuals = min_residuals

    def get_conformal_std(
        self,
        conn,
        city: str,
        season: str,
        lead_bucket: str,
        fallback_std: float,
    ) -> float | None:
        """
        Return conformal uncertainty as a std-equivalent (quantile / 1.96).

        Context hierarchy (uses first context with >= min_residuals):
          1. (city, season, lead_bucket)
          2. (city, season)
          3. (city)
          4. global

        Returns fallback_std if no context has enough data.
        NEVER raises.
        """
        try:
            contexts = [
                ("city=? AND season=? AND lead_bucket=?", (city, season, lead_bucket)),
                ("city=? AND season=?",                   (city, season)),
                ("city=?",                                (city,)),
                ("1=1",                                   ()),
            ]
            for where, params in contexts:
                rows = conn.execute(
                    f"SELECT abs_residual_f FROM forecast_residuals WHERE {where}",
                    params,
                ).fetchall()
                if len(rows) >= self.min_residuals:
                    values = sorted(r[0] for r in rows)
                    n = len(values)
                    idx = int(n * (1 - self.alpha))
                    idx = min(idx, n - 1)
                    quantile = values[idx]
                    return quantile / 1.96
            return fallback_std
        except Exception:
            return fallback_std
