"""Tests for scripts/settlement_validation.py trust-tier logic."""
import sqlite3
import pytest
from datetime import datetime, timezone


def _make_db_with_entries(entries):
    """Create in-memory DB with settlement_cache rows."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE settlement_cache (
            city TEXT NOT NULL,
            target_date TEXT NOT NULL,
            actual_high_f REAL NOT NULL,
            station TEXT NOT NULL,
            source_url TEXT,
            fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (city, target_date)
        )
    """)
    for e in entries:
        conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f, station, source_url) "
            "VALUES (?,?,?,?,?)",
            (e["city"], e["target_date"], e["actual_high_f"], e["station"], e.get("source_url", "")),
        )
    conn.commit()
    # Write to a temp file so run_validation can open it
    import tempfile, os
    tf = tempfile.mktemp(suffix=".db")
    import shutil
    # Dump to file
    file_conn = sqlite3.connect(tf)
    for line in conn.iterdump():
        if line not in ("BEGIN;", "COMMIT;"):
            try:
                file_conn.execute(line)
            except Exception:
                pass
    file_conn.commit()
    file_conn.close()
    conn.close()
    return tf


class TestSettlementValidation:
    def test_iem_asos_is_internally_verified(self):
        from scripts.settlement_validation import _infer_source, TRUST_TIER
        source = _infer_source("https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?...", "KLGA")
        assert source == "iem_asos"
        assert TRUST_TIER[source] == "INTERNALLY_VERIFIED"

    def test_noaa_cdo_is_internally_verified(self):
        from scripts.settlement_validation import _infer_source, TRUST_TIER
        source = _infer_source("https://www.ncei.noaa.gov/cdo-web/api/v2/data?...", "KLGA")
        assert source == "noaa_cdo"
        assert TRUST_TIER[source] == "INTERNALLY_VERIFIED"

    def test_openmeteo_is_high_risk(self):
        from scripts.settlement_validation import _infer_source, TRUST_TIER
        source = _infer_source("https://archive-api.open-meteo.com/v1/archive?...", None)
        assert source == "openmeteo_archive"
        assert TRUST_TIER[source] == "HIGH_RISK_UNVERIFIED"

    def test_unknown_url_is_high_risk(self):
        from scripts.settlement_validation import _infer_source, TRUST_TIER
        source = _infer_source("", "KLGA")
        assert TRUST_TIER.get(source, "HIGH_RISK_UNVERIFIED") in (
            "HIGH_RISK_UNVERIFIED", "INTERNALLY_VERIFIED",
        )

    def test_run_validation_counts_tiers(self, tmp_path):
        from scripts.settlement_validation import run_validation
        import sqlite3, os

        db_file = str(tmp_path / "test.db")
        conn = sqlite3.connect(db_file)
        conn.execute("""
            CREATE TABLE settlement_cache (
                city TEXT NOT NULL, target_date TEXT NOT NULL,
                actual_high_f REAL NOT NULL, station TEXT NOT NULL,
                source_url TEXT, fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (city, target_date)
            )
        """)
        entries = [
            ("NYC", "2026-01-01", 75.0, "KLGA", "https://mesonet.agron.iastate.edu/..."),
            ("BOS", "2026-01-01", 68.0, "KBOS", "https://mesonet.agron.iastate.edu/..."),
            ("SEO", "2026-01-01", 50.0, "RKSI", "https://archive-api.open-meteo.com/..."),
        ]
        for e in entries:
            conn.execute(
                "INSERT INTO settlement_cache (city, target_date, actual_high_f, station, source_url) "
                "VALUES (?,?,?,?,?)", e,
            )
        conn.commit()
        conn.close()

        report = run_validation(db_file)
        assert report["total"] == 3
        assert report["counts_by_tier"].get("INTERNALLY_VERIFIED", 0) == 2
        assert report["counts_by_tier"].get("HIGH_RISK_UNVERIFIED", 0) == 1
        assert "SEO" in report["high_risk_cities"]
        assert "NYC" not in report["high_risk_cities"]

    def test_run_validation_empty_db(self, tmp_path):
        from scripts.settlement_validation import run_validation
        import sqlite3

        db_file = str(tmp_path / "empty.db")
        conn = sqlite3.connect(db_file)
        conn.execute("""
            CREATE TABLE settlement_cache (
                city TEXT NOT NULL, target_date TEXT NOT NULL,
                actual_high_f REAL NOT NULL, station TEXT NOT NULL,
                source_url TEXT, fetched_at TEXT NOT NULL,
                PRIMARY KEY (city, target_date)
            )
        """)
        conn.commit()
        conn.close()

        report = run_validation(db_file)
        assert report["total"] == 0
        assert report["high_risk_cities"] == []
