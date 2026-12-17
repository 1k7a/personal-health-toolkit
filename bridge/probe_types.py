#!/usr/bin/env python3
"""Read-only type probe: counts, field names and date span, never values."""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILL = ROOT / "vendor" / "huawei-health-cloud-export" / "scripts"
sys.path.insert(0, str(SKILL))

import health as h  # noqa: E402


def timestamp_date(value):
    if not isinstance(value, (int, float)) or value < 1_000_000_000_000:
        return None
    return dt.datetime.fromtimestamp(value / 1000, h.ZONE).date().isoformat()


def rows_from(response):
    rows = []
    for key in ("detailInfos", "data", "sportStat"):
        group = response.get(key)
        if isinstance(group, list):
            rows.extend(row for row in group if isinstance(row, dict))
        elif isinstance(group, dict):
            for value in group.values():
                if isinstance(value, list):
                    rows.extend(row for row in value if isinstance(row, dict))
    return rows


def summarize(type_id, response):
    rows = rows_from(response)
    sample_fields = {}
    dates = []
    for row in rows:
        for key in ("startTime", "endTime", "recordDay"):
            if row.get(key) is not None:
                dates.append(row[key])
        points = row.get("samplePoints")
        if isinstance(points, list):
            for point in points:
                if isinstance(point, dict):
                    for key in point:
                        sample_fields[key] = sample_fields.get(key, 0) + 1
        elif isinstance(points, dict):
            for key, value in points.items():
                sample_fields[key] = sample_fields.get(key, 0) + 1
                if isinstance(value, dict):
                    for nested in value:
                        sample_fields[f"{key}.{nested}"] = sample_fields.get(f"{key}.{nested}", 0) + 1
    date_strings = []
    for value in dates:
        rendered = timestamp_date(value)
        if rendered:
            date_strings.append(rendered)
        elif isinstance(value, str) and len(value) >= 8:
            date_strings.append(value[:10])
    return {
        "type": type_id,
        "resultCode": response.get("resultCode"),
        "rows": len(rows),
        "topKeys": sorted(response.keys()),
        "dateMin": min(date_strings) if date_strings else None,
        "dateMax": max(date_strings) if date_strings else None,
        "sampleFields": dict(sorted(sample_fields.items())),
    }


def main():
    type_ids = [int(value) for value in sys.argv[1:]]
    if not type_ids:
        type_ids = [10006, 400020, 700017, 3, 400011, 300003]
    client = h.Client(ROOT / ".secrets" / "huawei-health" / "session.json")
    client.ready()
    for type_id in type_ids:
        try:
            response = client.query(
                "/dataQuery/health/getHealthDataByVersion",
                {
                    "type": type_id,
                    "dataType": 2,
                    "deviceCode": 0,
                    "version": 0,
                },
            )
            print(json.dumps(summarize(type_id, response), ensure_ascii=False))
        except Exception as error:  # noqa: BLE001 - diagnostic only
            print(json.dumps({
                "type": type_id,
                "error": type(error).__name__,
                "message": str(error),
            }, ensure_ascii=False))


if __name__ == "__main__":
    main()
