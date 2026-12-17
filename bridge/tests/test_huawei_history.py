import gzip
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

BRIDGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BRIDGE))

import huawei_history as history  # noqa: E402


class HistoryBackfillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.output = Path(self.temp.name) / "history"
        self.output.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_version_scan_resumes_from_saved_cursor(self):
        class FakeClient:
            def __init__(self):
                self.calls = []

            def query(self, path, params):
                self.calls.append((path, params.copy()))
                if params["version"] == 0:
                    return {
                        "currentVersion": 2,
                        "detailInfos": [
                            {"dataId": 1, "recordDay": 20261201, "startTime": 1, "endTime": 2}
                        ],
                    }
                return {
                    "currentVersion": 3,
                    "detailInfos": [
                        {"dataId": 2, "recordDay": 20261202, "startTime": 3, "endTime": 4}
                    ],
                }

        group = {
            "cloudType": 7,
            "category": 0,
            "endpoint": "/dataQuery/health/getHealthDataByVersion",
            "types": [{"typeId": 7, "name": "HEART_RATE", "subTypes": [], "fields": []}],
            "subTypeMap": {},
        }
        client = FakeClient()
        first = history.scan_cloud_group(
            client,
            self.output,
            group,
            3,
            history.RequestBudget(),
            max_pages=1,
        )
        self.assertEqual(first["status"], "partial")
        self.assertEqual(first["cursor"], 2)
        second = history.scan_cloud_group(
            client,
            self.output,
            group,
            3,
            history.RequestBudget(),
            max_pages=0,
        )
        self.assertTrue(second["complete"])
        self.assertEqual(second["records"], 2)
        self.assertEqual([call[1]["version"] for call in client.calls], [0, 2])

    def test_nested_measurements_extract_numeric_value(self):
        self.assertEqual(history.point_value('{"score":42,"grade":1}')[0], 42.0)
        self.assertEqual(history.point_value('{"avgSaturation":97.5}')[0], 97.5)
        self.assertEqual(
            history.point_value('{"bodyWeight":70.2,"conflictFlag":0}')[0],
            70.2,
        )

    def test_database_ingest_keeps_raw_points_and_builds_daily_tables(self):
        definitions = history.load_type_definitions()
        plan = history.build_cloud_plan(definitions)
        key_names = history.build_key_names(definitions)

        cloud7 = self.output / "raw" / "cloud-7"
        cloud7.mkdir(parents=True)
        page = {
            "kind": "cloud",
            "cloudType": 7,
            "category": 0,
            "endpoint": "/dataQuery/health/getHealthDataByVersion",
            "request": {"type": 7, "dataType": 2, "deviceCode": 0, "version": 0},
            "response": {
                "currentVersion": 10,
                "detailInfos": [
                    {
                        "dataId": "hr-1",
                        "recordId": "record-hr-1",
                        "startTime": 1796054400000,
                        "endTime": 1796054460000,
                        "type": 7,
                        "samplePoints": [
                            {
                                "key": "DATA_POINT_DYNAMIC_HEARTRATE",
                                "value": "72",
                                "startTime": 1796054400000,
                                "endTime": 1796054460000,
                            }
                        ],
                    }
                ],
            },
        }
        with gzip.open(cloud7 / "0000000000000.json.gz", "wt", encoding="utf-8") as stream:
            stream.write(json.dumps(page))

        cloud_weight = self.output / "raw" / "cloud-10006"
        cloud_weight.mkdir(parents=True)
        weight_page = {
            "kind": "cloud",
            "cloudType": 10006,
            "category": 0,
            "endpoint": "/dataQuery/health/getHealthDataByVersion",
            "request": {"type": 10006, "dataType": 2, "deviceCode": 0, "version": 0},
            "response": {
                "currentVersion": 10,
                "detailInfos": [
                    {
                        "dataId": "weight-1",
                        "recordId": "record-weight-1",
                        "startTime": 1796054400000,
                        "endTime": 1796054400000,
                        "type": 10006,
                        "samplePoints": [
                            {
                                "key": "WEIGHT_BODYFAT_BROAD",
                                "value": json.dumps({"bodyWeight": 70.5}),
                                "startTime": 1796054400000,
                                "endTime": 1796054400000,
                            }
                        ],
                    }
                ],
            },
        }
        with gzip.open(
            cloud_weight / "0000000000000.json.gz", "wt", encoding="utf-8"
        ) as stream:
            stream.write(json.dumps(weight_page))

        daily = self.output / "raw" / "daily" / "getSportsStat"
        daily.mkdir(parents=True)
        daily_page = {
            "kind": "daily",
            "endpoint": "getSportsStat",
            "path": "/dataQuery/sport/v2/getSportsStat",
            "request": {"startTime": 20261201, "endTime": 20261201},
            "response": {
                "sportStat": [
                    {
                        "recordDay": 20261201,
                        "dataSource": 999,
                        "deviceCode": 0,
                        "dataId": 0,
                        "sportBasicInfo": {
                            "steps": 1234,
                            "distance": 1000,
                            "calorie": 50000,
                            "duration": 20,
                        },
                    }
                ]
            },
        }
        with gzip.open(
            daily / "2026-12-01_2026-12-01.json.gz", "wt", encoding="utf-8"
        ) as stream:
            stream.write(json.dumps(daily_page))

        warehouse = history.build_warehouse(self.output, plan, key_names=key_names)
        self.assertGreaterEqual(warehouse["counts"]["records"], 3)
        self.assertEqual(warehouse["counts"]["bodyMeasurements"], 1)
        self.assertEqual(warehouse["counts"]["dailyActivity"], 1)
        connection = sqlite3.connect(self.output / "health.sqlite3")
        try:
            point = connection.execute(
                "SELECT key_name, value_num FROM time_series_points WHERE type_id = 7"
            ).fetchone()
            self.assertEqual(point, ("动态心率", 72.0))
            features = connection.execute(
                "SELECT steps, weight_kg, hr_avg FROM daily_features WHERE day = 20261201"
            ).fetchone()
            self.assertEqual(features, (1234, 70.5, 72.0))
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
