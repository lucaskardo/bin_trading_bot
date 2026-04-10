"""
Contextual MSE-based model weights with hierarchical shrinkage.

Algorithm (per spec):
  1. For each (city, model, season, lead_bucket) with >= 5 residuals: context_mse = mean(residual_f^2)
  2. Parent MSEs: (city, model) and global model
  3. SHRINK MSE FIRST: s = min_n / (n_obs + min_n); shrunk_mse = (1-s)*ctx + s*parent
  4. THEN convert: raw_weight = 1 / max(shrunk_mse, 0.1)
  5. THEN normalize per (city, season, lead_bucket): weights sum to 1
  6. Materialize sentinel fallback rows with '__ALL__' for lead_bucket / season

Never raises.
"""

import sqlite3
from datetime import datetime, timezone


_MIN_N = 30     # shrinkage denominator
_MIN_RESIDUALS = 5  # minimum observations for a context cell
_MATURITY_BUCKETS = ("short", "medium")  # buckets that must be mature before enabling


def check_contextual_weight_maturity(conn, min_per_bucket: int = 20) -> bool:
    """
    Return True if short AND medium lead buckets each have >= min_per_bucket residuals.

    When True, contextual weights are ready to be promoted from shadow to active.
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


def compute_contextual_weights(conn: sqlite3.Connection) -> None:
    """Compute and persist contextual model weights from forecast_residuals."""
    try:
        now = datetime.now(timezone.utc).isoformat()

        # --- Gather all (city, model, season, lead_bucket) contexts with enough data ---
        ctx_rows = conn.execute("""
            SELECT city, model_name, season, lead_bucket,
                   AVG(residual_f * residual_f) AS context_mse,
                   COUNT(*) AS n_obs
            FROM forecast_residuals
            GROUP BY city, model_name, season, lead_bucket
            HAVING COUNT(*) >= ?
        """, (_MIN_RESIDUALS,)).fetchall()

        if not ctx_rows:
            return

        # Parent MSE: (city, model) across all seasons and lead_buckets
        parent_city_model = {}
        for row in conn.execute("""
            SELECT city, model_name,
                   AVG(residual_f * residual_f) AS mse
            FROM forecast_residuals
            GROUP BY city, model_name
        """).fetchall():
            parent_city_model[(row[0], row[1])] = float(row[2])

        # Global MSE per model
        global_model_mse = {}
        for row in conn.execute("""
            SELECT model_name, AVG(residual_f * residual_f) AS mse
            FROM forecast_residuals
            GROUP BY model_name
        """).fetchall():
            global_model_mse[row[0]] = float(row[1])

        # --- Compute shrunk MSE and raw weights ---
        # Group by (city, season, lead_bucket) for normalization
        group_raw: dict[tuple, list[tuple]] = {}  # (city, season, lead_bucket) -> [(model, shrunk_mse)]

        for row in ctx_rows:
            city, model_name, season, lead_bucket = row[0], row[1], row[2], row[3]
            context_mse = float(row[4])
            n_obs = int(row[5])

            parent_mse = parent_city_model.get((city, model_name),
                         global_model_mse.get(model_name, context_mse))

            s = _MIN_N / (n_obs + _MIN_N)
            shrunk_mse = (1 - s) * context_mse + s * parent_mse
            shrinkage = s

            key = (city, season, lead_bucket)
            group_raw.setdefault(key, []).append((model_name, shrunk_mse, n_obs, shrinkage))

        # --- Normalize and write ---
        for (city, season, lead_bucket), entries in group_raw.items():
            raw_weights = [1.0 / max(e[1], 0.1) for e in entries]
            total = sum(raw_weights)
            for (model_name, shrunk_mse, n_obs, shrinkage), rw in zip(entries, raw_weights):
                weight = rw / total if total > 0 else 1.0 / len(entries)
                conn.execute(
                    """INSERT OR REPLACE INTO contextual_model_weights
                       (city, model_name, season, lead_bucket, weight, mse, n_obs, shrinkage, computed_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (city, model_name, season, lead_bucket, weight, shrunk_mse, n_obs, shrinkage, now),
                )

        # --- Sentinel fallback rows ---
        # (city, model, season, '__ALL__'): aggregated across lead_buckets
        city_model_season = conn.execute("""
            SELECT city, model_name, season,
                   AVG(residual_f * residual_f) AS mse,
                   COUNT(*) AS n_obs
            FROM forecast_residuals
            GROUP BY city, model_name, season
            HAVING COUNT(*) >= ?
        """, (_MIN_RESIDUALS,)).fetchall()

        if city_model_season:
            _write_sentinel_rows(conn, city_model_season, "__ALL__", now, key_cols=3)

        # (city, model, '__ALL__', '__ALL__'): aggregated across seasons too
        city_model_all = conn.execute("""
            SELECT city, model_name,
                   AVG(residual_f * residual_f) AS mse,
                   COUNT(*) AS n_obs
            FROM forecast_residuals
            GROUP BY city, model_name
            HAVING COUNT(*) >= ?
        """, (_MIN_RESIDUALS,)).fetchall()

        if city_model_all:
            _write_sentinel_rows_all(conn, city_model_all, now)

        conn.commit()
    except Exception:
        pass


def _write_sentinel_rows(conn, rows, sentinel_lead, now, key_cols):
    """Materialize sentinel rows collapsing lead_bucket to sentinel value."""
    group: dict[tuple, list] = {}
    for row in rows:
        city, model_name, season = row[0], row[1], row[2]
        mse, n_obs = float(row[3]), int(row[4])
        group.setdefault((city, season), []).append((model_name, mse, n_obs))

    for (city, season), entries in group.items():
        raw_weights = [1.0 / max(e[1], 0.1) for e in entries]
        total = sum(raw_weights)
        for (model_name, mse, n_obs), rw in zip(entries, raw_weights):
            weight = rw / total if total > 0 else 1.0 / len(entries)
            conn.execute(
                """INSERT OR REPLACE INTO contextual_model_weights
                   (city, model_name, season, lead_bucket, weight, mse, n_obs, shrinkage, computed_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (city, model_name, season, sentinel_lead, weight, mse, n_obs, 0.0, now),
            )


def _write_sentinel_rows_all(conn, rows, now):
    """Materialize sentinel rows with both season='__ALL__' and lead_bucket='__ALL__'."""
    group: dict[str, list] = {}
    for row in rows:
        city, model_name = row[0], row[1]
        mse, n_obs = float(row[2]), int(row[3])
        group.setdefault(city, []).append((model_name, mse, n_obs))

    for city, entries in group.items():
        raw_weights = [1.0 / max(e[1], 0.1) for e in entries]
        total = sum(raw_weights)
        for (model_name, mse, n_obs), rw in zip(entries, raw_weights):
            weight = rw / total if total > 0 else 1.0 / len(entries)
            conn.execute(
                """INSERT OR REPLACE INTO contextual_model_weights
                   (city, model_name, season, lead_bucket, weight, mse, n_obs, shrinkage, computed_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (city, model_name, "__ALL__", "__ALL__", weight, mse, n_obs, 0.0, now),
            )


def get_contextual_weights(conn: sqlite3.Connection, city: str, season: str, lead_bucket: str) -> dict:
    """
    Return {model_name: weight} for the given context.

    Hierarchy: (city, season, lead_bucket) → (city, season, __ALL__) → (city, __ALL__, __ALL__) → {}
    """
    try:
        for s, lb in [
            (season, lead_bucket),
            (season, "__ALL__"),
            ("__ALL__", "__ALL__"),
        ]:
            rows = conn.execute(
                "SELECT model_name, weight FROM contextual_model_weights "
                "WHERE city=? AND season=? AND lead_bucket=?",
                (city, s, lb),
            ).fetchall()
            if rows:
                return {r[0]: r[1] for r in rows}
        return {}
    except Exception:
        return {}
