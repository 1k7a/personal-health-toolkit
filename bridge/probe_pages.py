#!/usr/bin/env python3
"""Probe version pagination for long-term export without printing health values."""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILL = ROOT / "vendor" / "huawei-health-cloud-export" / "scripts"
sys.path.insert(0, str(SKILL))

import health as h  # noqa: E402


def date_of(value):
    if isinstance(value, (int, float)) and value > 1_000_000_000_000:
        return dt.datetime.fromtimestamp(value / 1000, h.ZONE).date().isoformat()
    return None


def main():
    type_ids = [int(value) for value in sys.argv[1:]] or [7, 9]
    client = h.Client(ROOT / ".secrets" / "huawei-health" / "session.json")
    client.ready()
    for type_id in type_ids:
        cursor = 0
        total = 0
        pages = []
        for page in range(1, 4):
            response = client.query(
                "/dataQuery/health/getHealthDataByVersion",
                {
                    "type": type_id,
                    "dataType": 2,
                    "deviceCode": 0,
                    "version": cursor,
                },
            )
            rows = response.get("detailInfos") or []
            dates = [
                rendered
                for row in rows
                if isinstance(row, dict)
                for rendered in (date_of(row.get("startTime")), date_of(row.get("endTime")))
                if rendered
            ]
            next_cursor = int(response.get("currentVersion") or 0)
            pages.append({
                "page": page,
                "rows": len(rows),
                "dateMin": min(dates) if dates else None,
                "dateMax": max(dates) if dates else None,
                "nextCursor": next_cursor,
            })
            total += len(rows)
            if next_cursor <= cursor:
                break
            cursor = next_cursor
        print(json.dumps({
            "type": type_id,
            "pages": pages,
            "totalRowsInProbe": total,
            "cursorAfterProbe": cursor,
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()
