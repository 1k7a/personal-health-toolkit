#!/usr/bin/env python3
"""Targeted, read-only Huawei Health probe for weight/body-composition records."""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILL = ROOT / "vendor" / "huawei-health-cloud-export" / "scripts"
sys.path.insert(0, str(SKILL))

import health as h  # noqa: E402


def summarize(path, response):
    if not isinstance(response, dict):
        return {"path": path, "type": type(response).__name__}
    data = response.get("data")
    detail = response.get("detailInfos")
    rows = []
    if isinstance(data, list):
        rows.extend(data)
    elif isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                rows.extend(value)
    if isinstance(detail, list):
        rows.extend(detail)
    fields = sorted({key for row in rows if isinstance(row, dict) for key in row})
    return {
        "path": path,
        "resultCode": response.get("resultCode"),
        "topKeys": sorted(response.keys()),
        "rows": len(rows),
        "fields": fields[:30],
    }


def main():
    client = h.Client(ROOT / ".secrets" / "huawei-health" / "session.json")
    client.ready()
    now = dt.datetime.now(h.ZONE)
    today = int(now.strftime("%Y%m%d"))
    start = int((now - dt.timedelta(days=365)).strftime("%Y%m%d"))

    calls = [
        (
            "/dataQuery/common/getSyncVersions",
            {"syncKeys": [{"type": 10006, "dataType": 2}]},
        ),
        (
            "/dataQuery/health/getHealthDataByVersion",
            {"type": 10006, "dataType": 2, "deviceCode": 0, "version": 0},
        ),
        (
            "/dataQuery/health/getHealthDataLatest",
            {"timestamp": int(now.timestamp() * 1000), "counts": 1, "type": 10006, "dataType": 2},
        ),
        (
            "/dataQuery/health/getHealthDataByRecordDay",
            {"recordDay": today, "type": 10006, "dataType": 2, "deviceCode": 0},
        ),
        (
            "/dataQuery/health/getHealthData",
            {
                "type": 10006,
                "queryType": 2,
                "dataType": 2,
                "deviceCode": 0,
                "startTime": start,
                "endTime": today,
            },
        ),
        (
            "/dataQuery/health/getHealthStat",
            {
                "startTime": start,
                "endTime": today,
                "types": [10006],
                "deviceCode": 0,
                "dataSource": 2,
            },
        ),
    ]
    for path, body in calls:
        try:
            response = client.query(path, body)
            print(json.dumps(summarize(path, response), ensure_ascii=False))
        except Exception as error:  # noqa: BLE001 - diagnostic only
            print(json.dumps({
                "path": path,
                "error": type(error).__name__,
                "message": str(error),
            }, ensure_ascii=False))


if __name__ == "__main__":
    main()
