#!/usr/bin/env python3
"""Read-only quality audit for the local Huawei Health warehouse."""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def rows(connection: sqlite3.Connection, query: str) -> list[tuple]:
    return connection.execute(query).fetchall()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        type=Path,
        default=ROOT / "exports" / "huawei-history" / "health.sqlite3",
    )
    parser.add_argument(
        "--inventory",
        type=Path,
        default=ROOT / "exports" / "huawei-history" / "inventory.json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "exports" / "huawei-history" / "audit.json",
    )
    args = parser.parse_args()
    if not args.database.is_file():
        raise SystemExit(f"Database not found: {args.database}")
    connection = sqlite3.connect(args.database)
    try:
        result = {
            "database": str(args.database),
            "databaseMB": round(args.database.stat().st_size / 1048576, 1),
            "integrity": rows(connection, "PRAGMA quick_check")[0][0],
            "counts": {
                table: rows(connection, f"SELECT COUNT(*) FROM {table}")[0][0]
                for table in (
                    "data_records",
                    "time_series_points",
                    "daily_activity",
                    "daily_health",
                    "body_measurements",
                    "sleep_sessions",
                    "workout_segments",
                    "workout_sessions",
                    "daily_features",
                )
            },
            "recordsByType": [
                {
                    "typeId": row[0],
                    "typeName": row[1],
                    "records": row[2],
                    "firstDay": row[3],
                    "lastDay": row[4],
                }
                for row in rows(
                    connection,
                    """
                    SELECT type_id, type_name, COUNT(*), MIN(record_day), MAX(record_day)
                    FROM data_records
                    WHERE type_id IS NOT NULL
                    GROUP BY type_id, type_name
                    ORDER BY COUNT(*) DESC
                    """,
                )
            ],
            "timeSeriesByType": [
                {
                    "typeId": row[0],
                    "points": row[1],
                    "firstDay": row[2],
                    "lastDay": row[3],
                }
                for row in rows(
                    connection,
                    """
                    SELECT type_id, COUNT(*), MIN(record_day), MAX(record_day)
                    FROM time_series_points
                    WHERE type_id IS NOT NULL
                    GROUP BY type_id
                    ORDER BY COUNT(*) DESC
                    """,
                )
            ],
            "sleepByType": [
                {
                    "typeId": row[0],
                    "sessions": row[1],
                    "firstDay": row[2],
                    "lastDay": row[3],
                }
                for row in rows(
                    connection,
                    """
                    SELECT type_id, COUNT(*), MIN(end_day), MAX(end_day)
                    FROM sleep_sessions
                    GROUP BY type_id
                    ORDER BY COUNT(*) DESC
                    """,
                )
            ],
            "sleepDaysWithMultipleTypes": rows(
                connection,
                """
                SELECT COUNT(*) FROM (
                    SELECT end_day
                    FROM sleep_sessions
                    GROUP BY end_day
                    HAVING COUNT(DISTINCT type_id) > 1
                )
                """,
            )[0][0],
            "body": {
                "measurements": rows(
                    connection,
                    """
                    SELECT COUNT(*), MIN(record_day), MAX(record_day),
                           SUM(height_cm IS NOT NULL), SUM(bmi IS NOT NULL)
                    FROM body_measurements
                    """,
                )[0],
            },
            "workoutSources": [
                {"source": row[0], "records": row[1]}
                for row in rows(
                    connection,
                    """
                    SELECT source, COUNT(*)
                    FROM data_records
                    WHERE source = 'cloud:1' OR source LIKE 'time:%'
                    GROUP BY source
                    """,
                )
            ],
            "workoutSessionStats": rows(
                connection,
                """
                SELECT COUNT(*), MIN(start_day), MAX(start_day),
                       ROUND(AVG(duration_min), 1), MAX(duration_min)
                FROM workout_sessions
                """,
            )[0],
            "workoutSessionsBySportType": [
                {"sportType": row[0], "sessions": row[1], "avgMinutes": row[2]}
                for row in rows(
                    connection,
                    """
                    SELECT sport_type, COUNT(*), ROUND(AVG(duration_min), 1)
                    FROM workout_sessions
                    GROUP BY sport_type
                    ORDER BY COUNT(*) DESC
                    """,
                )
            ],
            "dailyFeatureCoverage": {
                column: rows(
                    connection,
                    f"""
                    SELECT COUNT({column}), MIN(day), MAX(day)
                    FROM daily_features
                    WHERE {column} IS NOT NULL
                    """,
                )[0]
                for column in (
                    "steps",
                    "hr_avg",
                    "stress_avg",
                    "spo2_avg",
                    "sleep_minutes",
                    "weight_kg",
                    "workout_count",
                )
            },
        }
        if args.inventory.is_file():
            inventory = json.loads(args.inventory.read_text(encoding="utf-8"))
            result["inventory"] = {
                "status": inventory.get("status"),
                "summary": inventory.get("summary"),
                "groupStates": {
                    state: sum(
                        1
                        for group in inventory.get("cloudGroups", [])
                        if group.get("status") == state
                    )
                    for state in sorted(
                        {
                            group.get("status")
                            for group in inventory.get("cloudGroups", [])
                        }
                    )
                },
                "dailyStates": {
                    endpoint.get("endpoint"): endpoint.get("status")
                    for endpoint in inventory.get("dailyEndpoints", [])
                },
            }
        rendered = json.dumps(result, ensure_ascii=False, indent=2)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
