#!/usr/bin/env python3
"""List weight/body-composition sample keys and mapped field names only."""
from __future__ import annotations

import collections
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILL = ROOT / "vendor" / "huawei-health-cloud-export" / "scripts"
sys.path.insert(0, str(SKILL))

import health as h  # noqa: E402


def main():
    mapping = json.loads(
        (h.ROOT / "references" / "type-mapping.json").read_text(encoding="utf-8")
    )
    names = {}
    for item in mapping["types"]:
        for field in item.get("fields", []):
            health_type = field.get("healthType")
            if health_type is not None:
                names[str(health_type)] = field.get("name")
    client = h.Client(ROOT / ".secrets" / "huawei-health" / "session.json")
    client.ready()
    response = client.query(
        "/dataQuery/health/getHealthDataByVersion",
        {"type": 10006, "dataType": 2, "deviceCode": 0, "version": 0},
    )
    counts = collections.Counter()
    non_null = collections.Counter()
    rows = response.get("detailInfos") or []
    for row in rows:
        for point in row.get("samplePoints") or []:
            if not isinstance(point, dict):
                continue
            key = str(point.get("key"))
            counts[key] += 1
            if point.get("value") is not None:
                non_null[key] += 1
    print(json.dumps({
        "rows": len(rows),
        "keys": [
            {
                "key": key,
                "name": names.get(key),
                "occurrences": counts[key],
                "nonNull": non_null[key],
            }
            for key in sorted(counts, key=lambda item: int(item) if item.isdigit() else item)
        ],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
