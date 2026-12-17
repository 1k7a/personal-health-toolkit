from datetime import date, timedelta
import sqlite3
import sys
from pathlib import Path
import unittest


BRIDGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BRIDGE))

import analyze_history as analyzer  # noqa: E402


class AnalyzeHistoryTests(unittest.TestCase):
    def make_database(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute(
            "CREATE TABLE daily_features (day INTEGER, steps REAL, distance_km REAL)"
        )
        connection.execute(
            """
            CREATE TABLE sleep_sessions (
                type_id INTEGER,
                end_day INTEGER,
                start_ms INTEGER,
                end_ms INTEGER,
                duration_min REAL,
                sleep_score REAL,
                efficiency_pct REAL,
                deep_min REAL,
                light_min REAL,
                rem_min REAL,
                wake_min REAL,
                latency_min REAL
            )
            """
        )
        return connection

    def test_load_daily_includes_cutoff_and_excludes_later_days(self):
        connection = self.make_database()
        connection.executemany(
            "INSERT INTO daily_features (day, steps, distance_km) VALUES (?, ?, ?)",
            [
                (20260101, 10.0, 1.0),
                (20260102, 20.0, 2.0),
                (20260103, 30.0, 3.0),
            ],
        )

        rows = analyzer.load_daily(connection, date(2026, 1, 2))

        self.assertEqual([row["date"] for row in rows], [date(2026, 1, 1), date(2026, 1, 2)])

    def test_sleep_main_and_nap_use_disjoint_sessions(self):
        connection = self.make_database()
        start_ms = 1767225600000 - 8 * 3600 * 1000
        connection.execute(
            """
            INSERT INTO sleep_sessions VALUES
            (700013, 20260101, ?, ?, 300, 90, 95, 60, 180, 45, 15, 10),
            (700013, 20260101, ?, ?, 30, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
            (9, 20260101, ?, ?, 400, NULL, NULL, 100, 200, 80, 20, NULL)
            """,
            (start_ms, start_ms + 300 * 60 * 1000, start_ms, start_ms + 30 * 60 * 1000, start_ms, start_ms + 400 * 60 * 1000),
        )

        nights, quality = analyzer.load_sleep(connection, date(2026, 1, 2))

        night = nights[20260101]
        self.assertEqual(night["sleep_main_minutes"], 300)
        self.assertEqual(night["sleep_main_source_type"], 700013)
        self.assertEqual(night["sleep_nap_minutes"], 30)
        self.assertAlmostEqual(night["sleep_total_with_naps"], 330)
        self.assertAlmostEqual(night["stage_deep_pct"], 25.0)
        self.assertEqual(quality["excluded_long_sessions"], 0)
        self.assertEqual(quality["all_nights"], 1)

    def test_window_statement_uses_inclusive_date_boundaries(self):
        rows = [
            {
                "date": date(2026, 1, 1) + timedelta(days=offset),
                "steps": float(offset + 1),
            }
            for offset in range(40)
        ]

        current = analyzer.window_statement(rows, "steps", date(2026, 1, 10), date(2026, 1, 12))
        self.assertEqual(current["n"], 3)
        self.assertAlmostEqual(current["mean"], 11.0)

    def test_residual_map_uses_centered_inclusive_window(self):
        start = date(2026, 1, 1)
        rows = [
            {"date": start + timedelta(days=offset), "value": 0.0}
            for offset in range(29)
        ]
        middle = start + timedelta(days=14)
        rows[14]["value"] = 100.0

        residuals = analyzer.residual_map(rows, "value")

        self.assertAlmostEqual(residuals[analyzer.date_number(middle)], 100.0)
        self.assertEqual(len(residuals), 29)

    def test_residual_lag_pairs_use_the_next_calendar_day(self):
        start = date(2026, 1, 1)
        rows = [
            {
                "date": start + timedelta(days=offset),
                "x": 100.0 if offset == 10 else 0.0,
                "y": 100.0 if offset == 11 else 0.0,
            }
            for offset in range(15)
        ]

        result = analyzer.pair_analysis(rows, "x", "y", 1, "x -> y")

        self.assertEqual(result["n_residual"], 14)
        self.assertEqual(result["rho_residual"], 1.0)


if __name__ == "__main__":
    unittest.main()
