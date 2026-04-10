"""
SQLite state management for the weather trading bot.
Replaces JSON file state with crash-safe WAL-mode SQLite.
"""

import sqlite3
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "bot.db"

_local = threading.local()

# Set to True during test runs to block accidental production DB access.
_TESTING_MODE: bool = False
_PROD_BOT_DB = (Path(__file__).resolve().parent.parent / "data" / "bot.db").resolve()
_PROD_PAPER_DB = (Path(__file__).resolve().parent.parent / "data" / "paper_bot.db").resolve()


def get_connection() -> sqlite3.Connection:
    """Return a thread-local connection, creating it if needed."""
    if not hasattr(_local, "conn") or _local.conn is None:
        _local.conn = _open_connection(DB_PATH)
    return _local.conn


def _open_connection(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def transaction() -> Generator[sqlite3.Connection, None, None]:
    """Context manager that commits on success, rolls back on exception."""
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db(path: Path | None = None) -> sqlite3.Connection:
    """Create all tables if they don't exist. Returns the connection."""
    target = path or DB_PATH
    if _TESTING_MODE and Path(target).resolve() in (_PROD_BOT_DB, _PROD_PAPER_DB):
        raise RuntimeError(
            f"Tests must not use production databases: {Path(target).resolve()}"
        )
    conn = _open_connection(target)
    # Store as thread-local if using the default path
    if path is None:
        _local.conn = conn

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS markets (
            id                TEXT PRIMARY KEY,
            ticker            TEXT NOT NULL,
            city              TEXT NOT NULL,
            target_date       TEXT NOT NULL,
            market_type       TEXT NOT NULL DEFAULT 'high_temp',
            low_f             REAL,
            high_f            REAL,
            nws_station       TEXT,
            exchange          TEXT NOT NULL DEFAULT 'kalshi',
            status            TEXT NOT NULL DEFAULT 'open',
            created_at        TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS forecasts (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id         TEXT REFERENCES markets(id),
            city              TEXT NOT NULL,
            target_date       TEXT NOT NULL,
            model_name        TEXT NOT NULL,
            predicted_high_f  REAL NOT NULL,
            predicted_low_f   REAL,
            confidence        REAL,
            ensemble_members_json TEXT,
            run_id            TEXT,
            publish_time      TEXT,
            source_url        TEXT,
            fetched_at        TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS predictions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_name     TEXT NOT NULL,
            market_id         TEXT REFERENCES markets(id),
            ticker            TEXT NOT NULL,
            city              TEXT NOT NULL,
            target_date       TEXT NOT NULL,
            fair_value        REAL NOT NULL,
            market_price      REAL NOT NULL,
            executable_price  REAL,
            edge              REAL NOT NULL,
            executable_edge   REAL,
            confidence        REAL,
            consensus_f       REAL,
            agreement         REAL,
            n_models          INTEGER,
            is_shadow         INTEGER NOT NULL DEFAULT 0,
            outcome           REAL,
            actual_high_f     REAL,
            brier_score       REAL,
            realized_pnl      REAL,
            created_at        TEXT NOT NULL DEFAULT (datetime('now')),
            resolved_at       TEXT
        );

        CREATE TABLE IF NOT EXISTS positions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            prediction_id     INTEGER REFERENCES predictions(id),
            strategy_name     TEXT NOT NULL,
            market_id         TEXT REFERENCES markets(id),
            ticker            TEXT NOT NULL,
            city              TEXT NOT NULL,
            target_date       TEXT NOT NULL,
            high_f            REAL,
            low_f             REAL,
            market_type       TEXT,
            exchange          TEXT,
            side              TEXT NOT NULL,
            size_usd          REAL NOT NULL,
            entry_price       REAL NOT NULL,
            current_price     REAL,
            exit_price        REAL,
            status            TEXT NOT NULL DEFAULT 'OPENED',
            entry_reason      TEXT,
            exit_reason       TEXT,
            hold_time_hours   REAL,
            max_favorable_excursion REAL,
            max_adverse_excursion   REAL,
            realized_pnl      REAL,
            opened_at         TEXT NOT NULL DEFAULT (datetime('now')),
            closed_at         TEXT,
            updated_at        TEXT NOT NULL DEFAULT (datetime('now')),
            fair_value_at_entry   REAL,
            edge_at_entry         REAL,
            lead_hours_at_entry   REAL,
            consensus_f_at_entry  REAL
        );

        CREATE TABLE IF NOT EXISTS orders (
            id                TEXT PRIMARY KEY,
            position_id       INTEGER REFERENCES positions(id),
            ticker            TEXT NOT NULL,
            side              TEXT NOT NULL,
            order_type        TEXT NOT NULL DEFAULT 'limit',
            requested_price   REAL NOT NULL,
            requested_count   INTEGER NOT NULL,
            status            TEXT NOT NULL DEFAULT 'pending',
            exchange_order_id TEXT,
            created_at        TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS fills (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id          TEXT REFERENCES orders(id),
            position_id       INTEGER REFERENCES positions(id),
            fill_price        REAL NOT NULL,
            fill_count        INTEGER NOT NULL,
            fees_paid         REAL NOT NULL DEFAULT 0.0,
            execution_type    TEXT DEFAULT 'taker',
            filled_at         TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS live_orders (
            client_order_id   TEXT PRIMARY KEY,
            exchange_order_id TEXT,
            condition_id      TEXT,
            token_id          TEXT,
            side              TEXT,
            order_type        TEXT NOT NULL DEFAULT 'limit',
            limit_price       REAL,
            requested_size    REAL,
            matched_size      REAL NOT NULL DEFAULT 0,
            avg_fill_price    REAL,
            status            TEXT NOT NULL DEFAULT 'NEW',
            created_at        TEXT,
            updated_at        TEXT,
            signal_id         TEXT
        );

        CREATE TABLE IF NOT EXISTS correlation_matrix (
            city_a      TEXT NOT NULL,
            city_b      TEXT NOT NULL,
            correlation REAL NOT NULL,
            sample_size INTEGER NOT NULL DEFAULT 0,
            updated_at  TEXT NOT NULL,
            PRIMARY KEY (city_a, city_b)
        );

        CREATE TABLE IF NOT EXISTS signal_log (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_number     INTEGER,
            timestamp        TEXT,
            city             TEXT,
            target_date      TEXT,
            ticker           TEXT,
            market_type      TEXT,
            fair_value       REAL,
            market_price     REAL,
            executable_edge  REAL,
            side             TEXT,
            rejection_reason TEXT,
            confidence       REAL,
            consensus_f      REAL,
            threshold_f      REAL,
            eff_price        REAL,
            exec_price       REAL,
            strategy_name    TEXT DEFAULT 'value_entry'
        );

        CREATE TABLE IF NOT EXISTS portfolio (
            id                INTEGER PRIMARY KEY CHECK (id = 1),
            bankroll          REAL NOT NULL DEFAULT 10000.0,
            cash_available    REAL NOT NULL DEFAULT 10000.0,
            total_pnl         REAL NOT NULL DEFAULT 0.0,
            updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS daily_pnl (
            date              TEXT PRIMARY KEY,
            realized_pnl      REAL NOT NULL DEFAULT 0.0,
            unrealized_pnl    REAL NOT NULL DEFAULT 0.0,
            num_trades        INTEGER NOT NULL DEFAULT 0,
            num_wins          INTEGER NOT NULL DEFAULT 0,
            bankroll_eod      REAL,
            created_at        TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS strategy_metrics (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_name     TEXT NOT NULL,
            computed_at       TEXT NOT NULL DEFAULT (datetime('now')),
            trade_count       INTEGER NOT NULL DEFAULT 0,
            win_rate          REAL,
            sharpe            REAL,
            avg_brier         REAL,
            avg_edge          REAL,
            max_drawdown      REAL,
            score             REAL,
            is_live           INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS settlement_cache (
            city              TEXT NOT NULL,
            target_date       TEXT NOT NULL,
            actual_high_f     REAL NOT NULL,
            station           TEXT NOT NULL,
            source_url        TEXT,
            fetched_at        TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (city, target_date)
        );



        CREATE TABLE IF NOT EXISTS decision_audit (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            prediction_id     INTEGER REFERENCES predictions(id),
            position_id       INTEGER REFERENCES positions(id),
            strategy_name     TEXT NOT NULL,
            ticker            TEXT NOT NULL,
            city              TEXT,
            target_date       TEXT,
            provider_publish_time TEXT,
            model_run_time    TEXT,
            bot_fetch_time    TEXT,
            parse_to_signal_time TEXT,
            market_snapshot_time TEXT,
            order_sent_time   TEXT,
            fill_received_time TEXT,
            revision_confirmed INTEGER NOT NULL DEFAULT 0,
            revision_delta_f  REAL,
            source_models     TEXT,
            source_env        TEXT,
            created_at        TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS calibration_segments (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            computed_at       TEXT NOT NULL DEFAULT (datetime('now')),
            segment_kind      TEXT NOT NULL,
            segment_value     TEXT NOT NULL,
            trade_count       INTEGER NOT NULL DEFAULT 0,
            avg_brier         REAL,
            avg_outcome       REAL,
            avg_prediction    REAL
        );

        CREATE TABLE IF NOT EXISTS calibration_profiles (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            computed_at       TEXT NOT NULL DEFAULT (datetime('now')),
            segment_kind      TEXT NOT NULL,
            segment_value     TEXT NOT NULL,
            trade_count       INTEGER NOT NULL DEFAULT 0,
            avg_brier         REAL,
            avg_outcome       REAL,
            avg_prediction    REAL,
            prob_adjustment   REAL NOT NULL DEFAULT 0.0
        );


        CREATE TABLE IF NOT EXISTS experiments (
            id            TEXT PRIMARY KEY,
            description   TEXT,
            params_json   TEXT NOT NULL,
            baseline_brier  REAL,
            candidate_brier REAL,
            improvement_pct REAL,
            baseline_pnl  REAL,
            candidate_pnl REAL,
            trade_count   INTEGER,
            status        TEXT NOT NULL DEFAULT 'pending',
            created_at    TEXT NOT NULL DEFAULT (datetime('now')),
            completed_at  TEXT
        );

        CREATE TABLE IF NOT EXISTS promoted_params (
            key        TEXT PRIMARY KEY,
            value      REAL NOT NULL,
            source_exp TEXT,
            promoted_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS climate_history (
            station     TEXT NOT NULL,
            city        TEXT NOT NULL,
            date        TEXT NOT NULL,
            max_temp_f  REAL NOT NULL,
            PRIMARY KEY (station, date)
        );

        CREATE TABLE IF NOT EXISTS climate_stats (
            city        TEXT NOT NULL,
            month       INTEGER NOT NULL,
            mean_high_f REAL NOT NULL,
            std_high_f  REAL NOT NULL,
            p10_high_f  REAL NOT NULL,
            p90_high_f  REAL NOT NULL,
            n_years     INTEGER NOT NULL,
            PRIMARY KEY (city, month)
        );

        CREATE TABLE IF NOT EXISTS forecast_error_stats (
            city         TEXT NOT NULL,
            month        INTEGER NOT NULL,
            model        TEXT NOT NULL,
            lead_bucket  TEXT NOT NULL DEFAULT 'all',
            mean_error_f REAL,
            std_error_f  REAL,
            n            INTEGER NOT NULL,
            PRIMARY KEY (city, month, model, lead_bucket)
        );

        INSERT OR IGNORE INTO portfolio (id, bankroll, cash_available, total_pnl)
        VALUES (1, 10000.0, 10000.0, 0.0);

        CREATE TABLE IF NOT EXISTS cycle_history (
            id                      INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp               TEXT NOT NULL,
            cycle_number            INTEGER NOT NULL,
            markets_fetched         INTEGER DEFAULT 0,
            forecasts_fetched       INTEGER DEFAULT 0,
            signals_total           INTEGER DEFAULT 0,
            signals_executable      INTEGER DEFAULT 0,
            trades_executed         INTEGER DEFAULT 0,
            exits_triggered         INTEGER DEFAULT 0,
            positions_open          INTEGER DEFAULT 0,
            bankroll                REAL DEFAULT 0,
            portfolio_value         REAL DEFAULT 0,
            cycle_duration_seconds  REAL DEFAULT 0,
            errors_count            INTEGER DEFAULT 0,
            error_messages          TEXT,
            rejection_breakdown_json TEXT
        );

        CREATE TABLE IF NOT EXISTS error_journal (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp       TEXT NOT NULL,
            error_type      TEXT NOT NULL,
            error_message   TEXT,
            component       TEXT,
            city            TEXT,
            category        TEXT,
            resolved        INTEGER DEFAULT 0,
            resolution      TEXT,
            cycle_number    INTEGER
        );

        CREATE TABLE IF NOT EXISTS immune_memory (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp       TEXT NOT NULL,
            category        TEXT NOT NULL,
            component       TEXT NOT NULL,
            action          TEXT NOT NULL,
            success         INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS accuracy_stats (
            city            TEXT NOT NULL,
            model_name      TEXT NOT NULL,
            mae             REAL NOT NULL,
            n               INTEGER NOT NULL,
            computed_at     TEXT NOT NULL,
            PRIMARY KEY (city, model_name)
        );

        CREATE TABLE IF NOT EXISTS confidence_calibration (
            confidence_bucket   REAL NOT NULL PRIMARY KEY,
            actual_win_rate     REAL NOT NULL,
            trade_count         INTEGER NOT NULL,
            multiplier          REAL NOT NULL,
            computed_at         TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS param_versions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            version         INTEGER NOT NULL,
            key             TEXT NOT NULL,
            old_value       REAL NOT NULL,
            new_value       REAL NOT NULL,
            improvement_pct REAL NOT NULL,
            evidence_n      INTEGER NOT NULL,
            applied_at      TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS regret_log (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp           TEXT NOT NULL,
            ticker              TEXT NOT NULL,
            city                TEXT,
            target_date         TEXT,
            filter_reason       TEXT,
            would_have_won      INTEGER,
            pnl_missed          REAL,
            edge_at_filter      REAL,
            confidence_at_filter REAL
        );

        CREATE TABLE IF NOT EXISTS city_performance (
            city                    TEXT PRIMARY KEY,
            n_trades                INTEGER NOT NULL DEFAULT 0,
            win_rate                REAL,
            avg_pnl                 REAL,
            avg_forecast_error      REAL,
            avg_edge                REAL,
            recommended_min_edge    REAL,
            computed_at             TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS trade_outcomes (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp           TEXT NOT NULL,
            city                TEXT NOT NULL,
            market_type         TEXT,
            side                TEXT,
            entry_price         REAL,
            fair_value_at_entry REAL,
            edge_at_entry       REAL,
            size_usd            REAL,
            outcome             TEXT,
            pnl                 REAL,
            actual_temperature  REAL,
            forecast_error      REAL,
            model_name          TEXT,
            lead_hours          REAL,
            was_edge_real       INTEGER,
            optimal_side        TEXT,
            optimal_entry_price REAL
        );

        CREATE TABLE IF NOT EXISTS paper_trade_snapshots (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            position_id         INTEGER NOT NULL,
            cycle_number        INTEGER,
            snapshot_type       TEXT NOT NULL,  -- 'entry' | 'hold' | 'exit'
            timestamp           TEXT NOT NULL,
            market_price        REAL,
            fair_value          REAL,
            edge                REAL,
            entry_price         REAL,
            unrealized_pnl      REAL,
            hold_hours          REAL,
            consensus_f         REAL,
            model_agreement_std REAL,
            n_models            INTEGER,
            lead_hours          REAL
        );

        CREATE TABLE IF NOT EXISTS cycle_ledger (
            cycle_id        TEXT PRIMARY KEY,
            cycle_number    INTEGER,
            run_type        TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'open',
            code_version    TEXT NOT NULL,
            params_hash     TEXT NOT NULL,
            params_snapshot TEXT NOT NULL,
            started_at      TEXT NOT NULL,
            ended_at        TEXT,
            error_text      TEXT,
            notes           TEXT
        );

        CREATE TABLE IF NOT EXISTS execution_observations (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_id        TEXT,
            position_id     INTEGER,
            city            TEXT,
            side            TEXT,
            intended_price  REAL,
            fill_price      REAL,
            slippage_cents  REAL,
            depth_at_entry  REAL,
            spread_at_entry REAL,
            size_usd        REAL,
            fill_count      INTEGER,
            fees_paid       REAL,
            best_bid        REAL,
            best_ask        REAL,
            source_env      TEXT,
            recorded_at     TEXT NOT NULL
        );
    """)

    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_fc_city_date
          ON forecasts(city, target_date);
        CREATE INDEX IF NOT EXISTS idx_fc_city_date_model
          ON forecasts(city, target_date, model_name);
        CREATE INDEX IF NOT EXISTS idx_sc_city_date
          ON settlement_cache(city, target_date);
        CREATE INDEX IF NOT EXISTS idx_pos_status
          ON positions(status);
        CREATE INDEX IF NOT EXISTS idx_pred_strategy
          ON predictions(strategy_name, is_shadow, created_at);
    """)

    conn.commit()
    _migrate_schema(conn)
    return conn


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """
    Apply incremental schema migrations for existing databases.
    Uses ALTER TABLE ADD COLUMN which is a no-op if column already exists
    (wrapped in try/except for SQLite compatibility).
    """
    _add_column_if_missing(conn, "positions", "high_f", "REAL")
    _add_column_if_missing(conn, "positions", "low_f", "REAL")
    _add_column_if_missing(conn, "positions", "market_type", "TEXT")
    _add_column_if_missing(conn, "positions", "exchange", "TEXT")
    _add_column_if_missing(conn, "markets", "yes_token_id", "TEXT")
    _add_column_if_missing(conn, "markets", "no_token_id", "TEXT")
    _add_column_if_missing(conn, "trade_outcomes", "strategy_name", "TEXT")
    _add_column_if_missing(conn, "error_journal", "category", "TEXT")
    _add_column_if_missing(conn, "experiments", "baseline_pnl", "REAL")
    _add_column_if_missing(conn, "experiments", "candidate_pnl", "REAL")
    _add_column_if_missing(conn, "positions", "fair_value_at_entry", "REAL")
    _add_column_if_missing(conn, "positions", "edge_at_entry", "REAL")
    _add_column_if_missing(conn, "positions", "lead_hours_at_entry", "REAL")
    _add_column_if_missing(conn, "positions", "consensus_f_at_entry", "REAL")
    # Enriched entry metadata for analytics
    _add_column_if_missing(conn, "positions", "model_spread_f", "REAL")
    _add_column_if_missing(conn, "positions", "distance_to_threshold_f", "REAL")
    _add_column_if_missing(conn, "positions", "n_models_agreeing", "INTEGER")
    _add_column_if_missing(conn, "positions", "entry_fees", "REAL DEFAULT 0")
    _add_column_if_missing(conn, "decision_audit", "source_env", "TEXT")

    # Ensure cycle_history table exists for DBs created before this migration
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cycle_history (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp               TEXT NOT NULL,
                cycle_number            INTEGER NOT NULL,
                markets_fetched         INTEGER DEFAULT 0,
                forecasts_fetched       INTEGER DEFAULT 0,
                signals_total           INTEGER DEFAULT 0,
                signals_executable      INTEGER DEFAULT 0,
                trades_executed         INTEGER DEFAULT 0,
                exits_triggered         INTEGER DEFAULT 0,
                positions_open          INTEGER DEFAULT 0,
                bankroll                REAL DEFAULT 0,
                portfolio_value         REAL DEFAULT 0,
                cycle_duration_seconds  REAL DEFAULT 0,
                errors_count            INTEGER DEFAULT 0,
                error_messages          TEXT,
                rejection_breakdown_json TEXT
            )
        """)
    except Exception:
        pass

    # Add rejection_breakdown_json to existing cycle_history tables
    try:
        conn.execute("ALTER TABLE cycle_history ADD COLUMN rejection_breakdown_json TEXT")
    except Exception:
        pass  # column already exists
    _add_column_if_missing(conn, "cycle_history", "cycle_id", "TEXT")

    # Add forecast deduplication index (prevents 43k duplicate rows/day)
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_fc_dedup "
            "ON forecasts(city, target_date, model_name, run_id)"
        )
    except Exception:
        pass

    # Ensure error_journal table exists for DBs created before this migration
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS error_journal (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp       TEXT NOT NULL,
                error_type      TEXT NOT NULL,
                error_message   TEXT,
                component       TEXT,
                city            TEXT,
                category        TEXT,
                resolved        INTEGER DEFAULT 0,
                resolution      TEXT,
                cycle_number    INTEGER
            )
        """)
    except Exception:
        pass

    # Ensure immune_memory table exists for DBs created before this migration
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS immune_memory (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp       TEXT NOT NULL,
                category        TEXT NOT NULL,
                component       TEXT NOT NULL,
                action          TEXT NOT NULL,
                success         INTEGER NOT NULL DEFAULT 0
            )
        """)
    except Exception:
        pass

    # Phase 3 learning tables
    for _sql in [
        """CREATE TABLE IF NOT EXISTS accuracy_stats (
            city TEXT NOT NULL, model_name TEXT NOT NULL,
            mae REAL NOT NULL, n INTEGER NOT NULL, computed_at TEXT NOT NULL,
            PRIMARY KEY (city, model_name))""",
        """CREATE TABLE IF NOT EXISTS confidence_calibration (
            confidence_bucket REAL NOT NULL PRIMARY KEY,
            actual_win_rate REAL NOT NULL, trade_count INTEGER NOT NULL,
            multiplier REAL NOT NULL, computed_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS param_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, version INTEGER NOT NULL,
            key TEXT NOT NULL, old_value REAL NOT NULL, new_value REAL NOT NULL,
            improvement_pct REAL NOT NULL, evidence_n INTEGER NOT NULL,
            applied_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS regret_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
            ticker TEXT NOT NULL, city TEXT, target_date TEXT,
            filter_reason TEXT, would_have_won INTEGER,
            pnl_missed REAL, edge_at_filter REAL, confidence_at_filter REAL)""",
    ]:
        try:
            conn.execute(_sql)
        except Exception:
            pass

    # Add signal_log_id to regret_log for counterfactual deduplication
    _add_column_if_missing(conn, "regret_log", "signal_log_id", "INTEGER")

    # Ensure trade_outcomes table exists for DBs created before this migration
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trade_outcomes (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp           TEXT NOT NULL,
                city                TEXT NOT NULL,
                market_type         TEXT,
                side                TEXT,
                entry_price         REAL,
                fair_value_at_entry REAL,
                edge_at_entry       REAL,
                size_usd            REAL,
                outcome             TEXT,
                pnl                 REAL,
                actual_temperature  REAL,
                forecast_error      REAL,
                model_name          TEXT,
                lead_hours          REAL,
                was_edge_real       INTEGER,
                optimal_side        TEXT,
                optimal_entry_price REAL
            )
        """)
    except Exception:
        pass

    # Correlation matrix for data-driven VaR (Phase 4)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS correlation_matrix (
                city_a      TEXT NOT NULL,
                city_b      TEXT NOT NULL,
                correlation REAL NOT NULL,
                sample_size INTEGER NOT NULL DEFAULT 0,
                updated_at  TEXT NOT NULL,
                PRIMARY KEY (city_a, city_b)
            )
        """)
    except Exception:
        pass

    # Ensure live_orders table exists for OMS (Phase 2)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS live_orders (
                client_order_id   TEXT PRIMARY KEY,
                exchange_order_id TEXT,
                condition_id      TEXT,
                token_id          TEXT,
                side              TEXT,
                order_type        TEXT NOT NULL DEFAULT 'limit',
                limit_price       REAL,
                requested_size    REAL,
                matched_size      REAL NOT NULL DEFAULT 0,
                avg_fill_price    REAL,
                status            TEXT NOT NULL DEFAULT 'NEW',
                created_at        TEXT,
                updated_at        TEXT,
                signal_id         TEXT
            )
        """)
    except Exception:
        pass

    # city_performance table for existing DBs
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS city_performance (
                city                    TEXT PRIMARY KEY,
                n_trades                INTEGER NOT NULL DEFAULT 0,
                win_rate                REAL,
                avg_pnl                 REAL,
                avg_forecast_error      REAL,
                avg_edge                REAL,
                recommended_min_edge    REAL,
                computed_at             TEXT NOT NULL
            )
        """)
    except Exception:
        pass

    # paper_trade_snapshots for existing DBs
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS paper_trade_snapshots (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                position_id         INTEGER NOT NULL,
                cycle_number        INTEGER,
                snapshot_type       TEXT NOT NULL,
                timestamp           TEXT NOT NULL,
                market_price        REAL,
                fair_value          REAL,
                edge                REAL,
                entry_price         REAL,
                unrealized_pnl      REAL,
                hold_hours          REAL,
                consensus_f         REAL,
                model_agreement_std REAL,
                n_models            INTEGER,
                lead_hours          REAL
            )
        """)
    except Exception:
        pass

    # signal_log table for post-run analysis (Phase 3)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS signal_log (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_number     INTEGER,
                timestamp        TEXT,
                city             TEXT,
                target_date      TEXT,
                ticker           TEXT,
                market_type      TEXT,
                fair_value       REAL,
                market_price     REAL,
                executable_edge  REAL,
                side             TEXT,
                rejection_reason TEXT,
                confidence       REAL,
                consensus_f      REAL,
                threshold_f      REAL,
                eff_price        REAL,
                exec_price       REAL,
                strategy_name    TEXT DEFAULT 'value_entry'
            )
        """)
    except Exception:
        pass

    # cycle_health table for bulkhead component health tracking
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cycle_health (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_number   INTEGER NOT NULL,
                timestamp      TEXT NOT NULL,
                component      TEXT NOT NULL,
                status         TEXT NOT NULL
            )
        """)
    except Exception:
        pass

    # component_health table — queryable heartbeat per feature per cycle.
    # status: 'ran' | 'skipped_gated' | 'skipped_empty' | 'failed'
    # detail: reason for gate/skip, or result summary (e.g. "n_settlements=3 < 50")
    # cycle_id: provenance cycle UUID (from core/provenance.py)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS component_health (
                component TEXT NOT NULL,
                status    TEXT NOT NULL,
                ts        TEXT NOT NULL,
                detail    TEXT,
                cycle_id  TEXT
            )
        """)
    except Exception:
        pass
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_component_health_ts ON component_health(ts)")
    except Exception:
        pass

    # city_correlations table for data-driven VaR (Phase 5 KnowledgeStore)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS city_correlations (
                city_a TEXT NOT NULL,
                city_b TEXT NOT NULL,
                correlation REAL NOT NULL,
                n_obs INTEGER NOT NULL,
                computed_at TEXT NOT NULL,
                PRIMARY KEY (city_a, city_b)
            )
        """)
    except Exception:
        pass

    # edge_decay_params table for edge decay model (Phase 5 KnowledgeStore)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS edge_decay_params (
                lead_bucket TEXT PRIMARY KEY,
                alpha REAL NOT NULL,
                edge_0 REAL NOT NULL,
                optimal_exit_hours REAL NOT NULL,
                n_obs INTEGER NOT NULL,
                computed_at TEXT NOT NULL
            )
        """)
    except Exception:
        pass

    # strategy_registry for auto-promotion tracking
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS strategy_registry (
                name TEXT PRIMARY KEY,
                is_live INTEGER NOT NULL DEFAULT 0,
                promoted_at TEXT,
                signal_count INTEGER NOT NULL DEFAULT 0,
                hyp_pnl REAL,
                notes TEXT
            )
        """)
    except Exception:
        pass

    # opportunity_audit — logs ALL opportunities from sidecars each cycle
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS opportunity_audit (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_number         INTEGER NOT NULL,
                timestamp            TEXT NOT NULL,
                source               TEXT NOT NULL,
                market_id            TEXT NOT NULL,
                city                 TEXT,
                side                 TEXT,
                predicted_edge       REAL,
                confidence           REAL,
                epistemic_uncertainty REAL,
                policy_decision      TEXT,
                tier                 INTEGER,
                approved_size_usd    REAL
            )
        """)
    except Exception:
        pass

    # sidecar_stages — current promotion stage per sidecar
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sidecar_stages (
                name           TEXT PRIMARY KEY,
                stage          TEXT NOT NULL DEFAULT 'SHADOW',
                promoted_at    TEXT,
                demoted_at     TEXT,
                crash_count    INTEGER NOT NULL DEFAULT 0,
                crash_free_cycles INTEGER NOT NULL DEFAULT 0,
                updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
    except Exception:
        pass

    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS entry_verification (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                position_id INTEGER NOT NULL,
                city TEXT,
                target_date TEXT,
                edge_at_entry REAL,
                current_edge REAL,
                edge_ratio REAL,
                flag TEXT,
                verified_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
    except Exception:
        pass

    # loss_autopsy — per-city root-cause classification of LOST trades
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS loss_autopsy (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                city TEXT NOT NULL,
                root_cause TEXT NOT NULL,
                n_losses INTEGER,
                total_loss REAL,
                pct_of_city_losses REAL,
                computed_at TEXT NOT NULL
            )
        """)
    except Exception:
        pass

    # cycle_ledger — bot execution cycle provenance (separate from forecasts.run_id)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cycle_ledger (
                cycle_id        TEXT PRIMARY KEY,
                cycle_number    INTEGER,
                run_type        TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'open',
                code_version    TEXT NOT NULL,
                params_hash     TEXT NOT NULL,
                params_snapshot TEXT NOT NULL,
                started_at      TEXT NOT NULL,
                ended_at        TEXT,
                error_text      TEXT,
                notes           TEXT
            )
        """)
    except Exception:
        pass

    # execution_observations — fill-level execution quality logging
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS execution_observations (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_id        TEXT,
                position_id     INTEGER,
                city            TEXT,
                side            TEXT,
                intended_price  REAL,
                fill_price      REAL,
                slippage_cents  REAL,
                depth_at_entry  REAL,
                spread_at_entry REAL,
                size_usd        REAL,
                fill_count      INTEGER,
                fees_paid       REAL,
                best_bid        REAL,
                best_ask        REAL,
                source_env      TEXT,
                recorded_at     TEXT NOT NULL
            )
        """)
    except Exception:
        pass
    _add_column_if_missing(conn, "execution_observations", "best_bid", "REAL")
    _add_column_if_missing(conn, "execution_observations", "best_ask", "REAL")
    _add_column_if_missing(conn, "execution_observations", "source_env", "TEXT")

    # Session 1 lineage columns
    _add_column_if_missing(conn, "predictions", "cycle_id", "TEXT")
    _add_column_if_missing(conn, "predictions", "source_env", "TEXT")
    _add_column_if_missing(conn, "predictions", "signal_uid", "TEXT")
    _add_column_if_missing(conn, "positions", "cycle_id", "TEXT")
    _add_column_if_missing(conn, "positions", "source_env", "TEXT")
    _add_column_if_missing(conn, "orders", "cycle_id", "TEXT")
    _add_column_if_missing(conn, "orders", "source_env", "TEXT")
    _add_column_if_missing(conn, "fills", "cycle_id", "TEXT")
    _add_column_if_missing(conn, "fills", "source_env", "TEXT")
    _add_column_if_missing(conn, "signal_log", "cycle_id", "TEXT")
    _add_column_if_missing(conn, "signal_log", "source_env", "TEXT")
    _add_column_if_missing(conn, "signal_log", "signal_uid", "TEXT")
    _add_column_if_missing(conn, "signal_log", "decision_margin", "REAL")
    _add_column_if_missing(conn, "signal_log", "kelly_fraction", "REAL")
    _add_column_if_missing(conn, "signal_log", "size_usd_proposed", "REAL")
    _add_column_if_missing(conn, "trade_outcomes", "cycle_id", "TEXT")
    _add_column_if_missing(conn, "trade_outcomes", "source_env", "TEXT")
    _add_column_if_missing(conn, "forecasts", "source_env", "TEXT")

    # Session 6: drift_stream_state table
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS drift_stream_state (
                stream_name      TEXT NOT NULL,
                scope_key        TEXT NOT NULL DEFAULT '',
                baseline_mean    REAL NOT NULL DEFAULT 0,
                baseline_std     REAL NOT NULL DEFAULT 1,
                cusum_pos        REAL NOT NULL DEFAULT 0,
                cusum_neg        REAL NOT NULL DEFAULT 0,
                n_updates        INTEGER NOT NULL DEFAULT 0,
                drift_detected   INTEGER NOT NULL DEFAULT 0,
                alert_started_at TEXT,
                recovery_streak  INTEGER NOT NULL DEFAULT 0,
                last_updated     TEXT NOT NULL,
                PRIMARY KEY (stream_name, scope_key)
            )
        """)
    except Exception:
        pass

    # Session 5: contextual_model_weights table
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS contextual_model_weights (
                city        TEXT NOT NULL,
                model_name  TEXT NOT NULL,
                season      TEXT NOT NULL,
                lead_bucket TEXT NOT NULL,
                weight      REAL NOT NULL,
                mse         REAL,
                n_obs       INTEGER NOT NULL,
                shrinkage   REAL NOT NULL DEFAULT 0,
                computed_at TEXT NOT NULL,
                PRIMARY KEY (city, model_name, season, lead_bucket)
            )
        """)
    except Exception:
        pass

    # Session 3: forecast_residuals table
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS forecast_residuals (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                forecast_id     INTEGER NOT NULL,
                city            TEXT NOT NULL,
                target_date     TEXT NOT NULL,
                model_name      TEXT NOT NULL,
                lead_bucket     TEXT NOT NULL,
                season          TEXT NOT NULL,
                predicted_f     REAL NOT NULL,
                actual_f        REAL NOT NULL,
                residual_f      REAL NOT NULL,
                abs_residual_f  REAL NOT NULL,
                consensus_f     REAL,
                recorded_at     TEXT NOT NULL,
                UNIQUE(forecast_id)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_resid_ctx "
            "ON forecast_residuals(city, season, lead_bucket)"
        )
    except Exception:
        pass

    # Phase 2: source_env column for forecast_residuals (table created in Session 3 above)
    _add_column_if_missing(conn, "forecast_residuals", "source_env", "TEXT")

    # BUG-2 fix: per-sidecar legacy data fence for PromotionLadder queries
    _add_column_if_missing(conn, "sidecar_stages", "quarantine_start_at", "TEXT")

    # v4.2 performance indexes (added after all columns/tables are created)
    for _idx_sql in [
        "CREATE INDEX IF NOT EXISTS idx_pred_cycle ON predictions(cycle_id)",
        "CREATE INDEX IF NOT EXISTS idx_pred_siguid ON predictions(signal_uid)",
        "CREATE INDEX IF NOT EXISTS idx_siglog_cycle ON signal_log(cycle_id)",
        "CREATE INDEX IF NOT EXISTS idx_siglog_siguid ON signal_log(signal_uid)",
        "CREATE INDEX IF NOT EXISTS idx_pos_cycle ON positions(cycle_id)",
        "CREATE INDEX IF NOT EXISTS idx_ord_cycle ON orders(cycle_id)",
        "CREATE INDEX IF NOT EXISTS idx_fill_cycle ON fills(cycle_id)",
        "CREATE INDEX IF NOT EXISTS idx_to_cycle ON trade_outcomes(cycle_id)",
        "CREATE INDEX IF NOT EXISTS idx_fc_srcenv ON forecasts(source_env)",
        "CREATE INDEX IF NOT EXISTS idx_execobs_cycle ON execution_observations(cycle_id, position_id)",
    ]:
        try:
            conn.execute(_idx_sql)
        except Exception:
            pass

    # One-time cleanup: delete promoted_params derived from autoresearch experiments
    # that used the broken walk_forward_pnl formula (fixed 2026-04-05). These
    # promotions evaluated candidates against incorrect PnL and must be re-derived.
    try:
        conn.execute(
            "DELETE FROM promoted_params WHERE source_exp LIKE 'autoresearch%'"
        )
    except Exception:
        pass  # table may not exist in very old DBs

    # Phase 0: system_audit_log for mutation auditing (append-only)
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS system_audit_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp       TEXT NOT NULL,
                actor           TEXT NOT NULL,
                action          TEXT NOT NULL,
                target_type     TEXT,
                target_id       TEXT,
                before_value    TEXT,
                after_value     TEXT,
                reason          TEXT,
                request_id      TEXT,
                actor_ip        TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON system_audit_log(timestamp);
            CREATE INDEX IF NOT EXISTS idx_audit_action ON system_audit_log(action);
            CREATE INDEX IF NOT EXISTS idx_audit_target ON system_audit_log(target_type, target_id);
        """)
    except Exception:
        pass

    conn.commit()


def _add_column_if_missing(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    col_type: str,
) -> None:
    """Add a column to a table if it doesn't already exist."""
    existing = {
        row[1]
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


def record_component_health(
    conn: sqlite3.Connection,
    cycle_number: int,
    component: str,
    status: str,
    detail: str | None = None,
    cycle_id: str | None = None,
) -> None:
    """Record ok/failed/ran/gated status for a component. Best-effort — never raises.

    Writes to both cycle_health (legacy) and component_health (new queryable table).
    status values: 'ok' | 'failed' | 'ran' | 'skipped_gated' | 'skipped_empty'
    detail: human-readable reason for gate/skip or result summary.
    cycle_id: provenance UUID from core/provenance.py (optional).
    """
    try:
        from datetime import datetime, timezone
        _ts = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO cycle_health (cycle_number, timestamp, component, status) VALUES (?,?,?,?)",
            (cycle_number, _ts, component, status),
        )
        conn.execute(
            "INSERT INTO component_health (component, status, ts, detail, cycle_id) VALUES (?,?,?,?,?)",
            (component, status, _ts, detail, cycle_id),
        )
        conn.commit()
    except Exception:
        pass


def log_error(
    conn: sqlite3.Connection,
    error_type: str,
    error_message: str,
    component: str = "",
    city: str = "",
    cycle_number: int = 0,
) -> None:
    """Log an error to error_journal. Best-effort — never raises."""
    try:
        from datetime import datetime, timezone
        from risk.immune_system import classify_error
        category = classify_error(error_type, str(error_message))
        conn.execute(
            "INSERT INTO error_journal "
            "(timestamp, error_type, error_message, component, city, category, cycle_number) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                datetime.now(timezone.utc).isoformat(),
                error_type,
                str(error_message)[:2000],
                component,
                city,
                category,
                cycle_number,
            ),
        )
        conn.commit()
    except Exception:
        pass


def check_parameter_drift(conn: sqlite3.Connection) -> dict:
    """Compare recent 50 trades to previous 50. Returns drift info."""
    try:
        recent = conn.execute("""
            SELECT AVG(pnl), COUNT(*),
                   AVG(CASE WHEN pnl > 0 THEN 1.0 ELSE 0.0 END) as win_rate
            FROM trade_outcomes ORDER BY id DESC LIMIT 50
        """).fetchone()
        previous = conn.execute("""
            SELECT AVG(pnl), COUNT(*),
                   AVG(CASE WHEN pnl > 0 THEN 1.0 ELSE 0.0 END) as win_rate
            FROM (SELECT pnl, id FROM trade_outcomes ORDER BY id DESC LIMIT 100)
            WHERE id NOT IN (SELECT id FROM trade_outcomes ORDER BY id DESC LIMIT 50)
        """).fetchone()
        if (
            recent and previous
            and previous[0] is not None
            and recent[0] is not None
            and recent[1] >= 10
        ):
            if recent[0] < previous[0] * 0.80:
                return {
                    "drift_detected": True,
                    "recent_avg_pnl": recent[0],
                    "previous_avg_pnl": previous[0],
                    "recent_win_rate": recent[2],
                    "recommendation": "Run param_sweep to check if defaults need updating",
                }
    except Exception:
        pass
    return {"drift_detected": False}


def assert_db_integrity(conn: sqlite3.Connection | None = None) -> None:
    """Run PRAGMA integrity_check and raise if not OK."""
    c = conn or get_connection()
    result = c.execute("PRAGMA integrity_check").fetchone()
    if result[0] != "ok":
        raise RuntimeError(f"DB integrity check failed: {result[0]}")


STARTING_BANKROLL = 10_000.0
_CLOSED_STATUSES = ("WON", "LOST", "EXITED_STOP", "EXITED_CONVERGENCE", "EXITED_PRE_SETTLEMENT")


def check_accounting(conn: sqlite3.Connection) -> list[str]:
    """Verify the canonical accounting identity.

    Returns a list of error strings; empty list means all invariants hold.

    # Canonical paper-trading accounting identity:
    #   cash_available = STARTING_BANKROLL
    #                    + SUM(realized_pnl for closed positions)
    #                    - SUM(size_usd for open positions)
    #                    - SUM(entry_fees for open positions)
    #   bankroll == cash_available  (always synced)
    #   total_pnl == SUM(realized_pnl)  (no drift, tolerance $1)
    #   cash_available == expected_cash  (tolerance $2, includes entry fees)
    """
    closed_placeholders = ",".join("?" * len(_CLOSED_STATUSES))
    port = conn.execute(
        "SELECT bankroll, total_pnl, cash_available FROM portfolio WHERE id=1"
    ).fetchone()
    if port is None:
        return ["portfolio row missing"]

    realized = conn.execute(
        "SELECT COALESCE(SUM(realized_pnl), 0) FROM positions WHERE realized_pnl IS NOT NULL"
    ).fetchone()[0]

    open_cost_row = conn.execute(
        f"SELECT COALESCE(SUM(size_usd), 0) AS cost, COALESCE(SUM(entry_fees), 0) AS fees "
        f"FROM positions WHERE status NOT IN ({closed_placeholders})",
        _CLOSED_STATUSES,
    ).fetchone()
    open_cost = open_cost_row["cost"] if open_cost_row else 0.0
    open_fees = open_cost_row["fees"] if open_cost_row else 0.0

    zombies = conn.execute(
        f"SELECT COUNT(*) FROM positions "
        f"WHERE size_usd <= 0 AND status NOT IN ({closed_placeholders})",
        _CLOSED_STATUSES,
    ).fetchone()[0]

    errors: list[str] = []
    if abs(port["total_pnl"] - realized) > 1.0:
        errors.append(
            f"total_pnl drift: portfolio={port['total_pnl']:.2f} vs sum(realized_pnl)={realized:.2f}"
        )
    if abs(port["bankroll"] - port["cash_available"]) > 1.0:
        errors.append(
            f"bankroll/cash mismatch: bankroll={port['bankroll']:.2f} vs cash_available={port['cash_available']:.2f}"
        )
    # Bankroll = starting + realized_pnl(net of closed fees) - open_position_cost - open_entry_fees
    expected_cash = STARTING_BANKROLL + realized - open_cost - open_fees
    if abs(port["cash_available"] - expected_cash) > 2.0:
        errors.append(
            f"cash conservation violated: cash_available={port['cash_available']:.2f} "
            f"expected={expected_cash:.2f} "
            f"(starting={STARTING_BANKROLL:.2f} + realized={realized:.2f} "
            f"- open_cost={open_cost:.2f} - open_fees={open_fees:.2f})"
        )
    if zombies > 0:
        errors.append(f"{zombies} zombie position(s) with size_usd<=0 still open")
    return errors


def migrate_from_json(
    json_dir: str | Path | None = None,
    db_path: Path | None = None,
) -> dict[str, int]:
    """
    Import existing JSON state files into SQLite on first run.
    Returns counts of records migrated per entity type.
    """
    counts: dict[str, int] = {"markets": 0, "predictions": 0, "positions": 0}

    if json_dir is None:
        json_dir = Path(__file__).parent.parent / "state_legacy"
    json_dir = Path(json_dir)

    conn = get_connection() if db_path is None else _open_connection(db_path)

    # Migrate markets
    markets_file = json_dir / "markets.json"
    if markets_file.exists():
        with open(markets_file) as f:
            markets: list[dict[str, Any]] = json.load(f)
        for m in markets:
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO markets
                       (id, ticker, city, target_date, market_type, low_f, high_f,
                        nws_station, exchange, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        m.get("id", m.get("ticker", "")),
                        m.get("ticker", ""),
                        m.get("city", ""),
                        m.get("target_date", ""),
                        m.get("market_type", "high_temp"),
                        m.get("low_f"),
                        m.get("high_f"),
                        m.get("nws_station"),
                        m.get("exchange", "kalshi"),
                        m.get("status", "open"),
                    ),
                )
                counts["markets"] += 1
            except sqlite3.IntegrityError:
                pass

    # Migrate predictions (from legacy trade log JSONL or JSON list)
    for fname in ["predictions.json", "trade_log.jsonl", "trade_log.json"]:
        pred_file = json_dir / fname
        if not pred_file.exists():
            continue
        try:
            if fname.endswith(".jsonl"):
                with open(pred_file) as f:
                    preds = [json.loads(line) for line in f if line.strip()]
            else:
                with open(pred_file) as f:
                    preds = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue

        for p in preds:
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO predictions
                       (strategy_name, ticker, city, target_date, fair_value,
                        market_price, edge, is_shadow, outcome, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        p.get("strategy_name", "legacy"),
                        p.get("ticker", ""),
                        p.get("city", ""),
                        p.get("target_date", ""),
                        p.get("fair_value", p.get("model_prob", 0.5)),
                        p.get("market_price", 0.5),
                        p.get("edge", 0.0),
                        p.get("is_shadow", 0),
                        p.get("outcome"),
                        p.get("created_at", ""),
                    ),
                )
                counts["predictions"] += 1
            except sqlite3.IntegrityError:
                pass

    conn.commit()
    return counts


def rotate_backup(db_path: "str | Path", n_keep: int = 5, conn=None) -> "Path":
    """
    Create a timestamped backup of the SQLite database and prune old backups.

    Uses the SQLite Online Backup API (conn.backup()) so the copy is
    consistent even while the database is open and under active write load.

    Backups are written alongside the source file as:
        <db_stem>_backup_<YYYYMMDD_HHMMSS>.db

    Only the <n_keep> most-recent backups are retained; older ones are deleted.

    Args:
        db_path: Path to the live SQLite database.
        n_keep:  Number of backup files to keep (default 5).
        conn:    Optional existing connection to use as backup source. When
                 provided, no new sqlite3.connect() is opened for the source,
                 eliminating lock contention in autoloop.

    Returns:
        Path to the newly created backup file.
    """
    from pathlib import Path as _Path
    from datetime import datetime, timezone

    db_path = _Path(db_path)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_path = db_path.parent / f"{db_path.stem}_backup_{ts}.db"

    if conn is not None:
        dst = sqlite3.connect(str(backup_path))
        try:
            conn.backup(dst)
        finally:
            dst.close()
    else:
        src = sqlite3.connect(str(db_path))
        try:
            dst = sqlite3.connect(str(backup_path))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()

    # Prune: keep only the n_keep most-recent backups
    pattern = f"{db_path.stem}_backup_*.db"
    backups = sorted(db_path.parent.glob(pattern))
    for old in backups[:-n_keep]:
        try:
            old.unlink()
        except OSError:
            pass

    return backup_path
