#!/usr/bin/env python3
"""Resumable Huawei Health full-history export and local SQLite warehouse."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = ROOT / "vendor" / "huawei-health-cloud-export"
SCRIPTS = SKILL_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import health as h  # noqa: E402
import export as upstream  # noqa: E402

DEFAULT_SESSION = ROOT / ".secrets" / "huawei-health" / "session.json"
DEFAULT_OUTPUT = ROOT / "exports" / "huawei-history"
APP_VERSION = "17.0.10.300"
SOURCE_LABEL = f"huawei-health-private/{APP_VERSION}"
ZONE = h.ZONE
SPORT_VERSION = "/dataQuery/sport/getSportsDataByVersion"
TRACK_VERSION = "/dataQuery/path/getMotionPathByVersion"
VERSIONS = "/dataQuery/common/getSyncVersions"
EXCLUDED_TYPES = {500029, 300003, 300004, 700018}
EXCLUDED_CLOUDS = {
    33001: "合并跑步/骑行记录的云端映射与参数尚未验证，避免把未知结果写成空数据。",
}
EXCLUDED_TYPE_REASONS = {
    value: "该类型已实测返回1001，当前会话不能稳定读取。" for value in EXCLUDED_TYPES
}
CORE_TYPES = {
    3: "BASIC_SLEEP",
    4: "BLOOD_GLUCOSE",
    7: "HEART_RATE",
    9: "PROFESSIONAL_SLEEP",
    11: "STRESS",
    15: "LEGACY_ECG",
    16: "BLOOD_OXYGEN_SATURATION",
    18: "BODY_THERMOMETER",
    19: "BLOOD_OXYGEN_REMIND",
    21: "URIC_ACID",
}
STAT_CONTAINERS = (
    "detailInfos",
    "data",
    "sportStat",
    "professionalSleepTotal",
    "heartRateTotal",
    "stressTotal",
    "statisticTotal",
    "sleepTotal",
    "sleepTotals",
    "bloodOxygenSaturationTotal",
    "bradycardiaAlarmTotal",
    "exerciseIntensityTotal",
    "heartRateRiseAlarmTotal",
    "menstrualTotal",
)
KEY_NAMES: dict[str, str] = {}
DAILY_ENDPOINTS = {
    "getSportsStat": {
        "path": "/dataQuery/sport/v2/getSportsStat",
        "days": 31,
        "params": lambda start, end: {
            "startTime": int(start.strftime("%Y%m%d")),
            "endTime": int(end.strftime("%Y%m%d")),
            "dataSource": 2,
            "deviceCode": 0,
        },
    },
    "getHealthStat": {
        "path": "/dataQuery/health/getHealthStat",
        "days": 31,
        "params": lambda start, end: {
            "startTime": int(start.strftime("%Y%m%d")),
            "endTime": int(end.strftime("%Y%m%d")),
            "dataSource": 2,
            "deviceCode": 0,
            "types": [3, 7, 9, 11, 16],
        },
    },
    "getSleepStat": {
        "path": "/dataQuery/sport/getSleepStat",
        "days": 31,
        "params": lambda start, end: {
            "startTime": int(start.strftime("%Y%m%d")),
            "endTime": int(end.strftime("%Y%m%d")),
            "dataSource": 2,
            "deviceCode": 0,
        },
    },
    "getSportsDimenStat": {
        "path": "/dataQuery/sport/getSportsDimenStat",
        "days": 31,
        "params": lambda start, end: {
            "startTime": int(start.strftime("%Y%m%d")),
            "endTime": int(end.strftime("%Y%m%d")),
            "dataSource": 2,
        },
    },
    "getSportsDataByTime": {
        "path": "/dataQuery/sport/getSportsDataByTime",
        "days": 7,
        "params": lambda start, end: {
            "queryType": 2,
            "dataType": 2,
            "deviceCode": 0,
            "startTime": int(
                dt.datetime.combine(start, dt.time.min).replace(tzinfo=ZONE).timestamp() * 1000
            ),
            "endTime": int(
                (
                    dt.datetime.combine(end, dt.time.min).replace(tzinfo=ZONE)
                    + dt.timedelta(days=1)
                ).timestamp()
                * 1000
            )
            - 1,
            "sportTypes": [6, 7, 8],
        },
    },
}


class BackfillError(Exception):
    pass


class StopBackfill(BackfillError):
    pass


class PauseBackfill(BackfillError):
    pass


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def iso_now() -> str:
    return dt.datetime.now(ZONE).isoformat(timespec="seconds")


def json_text(value: Any, *, pretty: bool = False) -> str:
    if pretty:
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)


def write_json_atomic(path: Path, value: Any, *, pretty: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json_text(value, pretty=pretty), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def write_gzip_json_atomic(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=6) as stream:
            stream.write(json_text(value))
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_gzip_json(path: Path) -> Any:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


def load_type_definitions() -> list[dict[str, Any]]:
    raw = json.loads((SKILL_ROOT / "references/type-mapping.json").read_text(encoding="utf-8"))
    definitions: dict[int, dict[str, Any]] = {}
    for item in raw["types"]:
        definitions[int(item["typeId"])] = item
    for type_id, name in CORE_TYPES.items():
        definitions.setdefault(
            type_id,
            {
                "typeId": type_id,
                "name": name,
                "category": 0,
                "cloudType": type_id,
                "subTypes": [],
                "fields": [],
            },
        )
    return [definitions[key] for key in sorted(definitions)]


def build_cloud_plan(definitions: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    plan: dict[int, dict[str, Any]] = {}
    for item in definitions:
        type_id = int(item["typeId"])
        category = item.get("category")
        cloud_type = item.get("cloudType")
        if category not in (0, 1, 2) or cloud_type is None:
            continue
        cloud_type = int(cloud_type)
        if type_id in EXCLUDED_TYPES:
            continue
        group = plan.setdefault(
            cloud_type,
            {
                "cloudType": cloud_type,
                "category": category,
                "endpoint": {
                    0: "/dataQuery/health/getHealthDataByVersion",
                    1: "/dataQuery/sequence/getSampleSequenceByVersion",
                    2: "/dataQuery/health/getHealthStatisticsByVersion",
                }[category],
                "types": [],
                "subTypeMap": {},
            },
        )
        if group["category"] != category:
            raise BackfillError(f"Cloud type {cloud_type} maps to multiple categories")
        type_info = {
            "typeId": type_id,
            "name": item.get("name") or str(type_id),
            "subTypes": [int(value) for value in (item.get("subTypes") or [])],
            "fields": item.get("fields") or [],
        }
        group["types"].append(type_info)
        for sub_type in type_info["subTypes"]:
            group["subTypeMap"][sub_type] = type_info
    for cloud_type, reason in EXCLUDED_CLOUDS.items():
        plan.pop(cloud_type, None)
    return plan


def build_key_names(definitions: list[dict[str, Any]]) -> dict[str, str]:
    names: dict[str, str] = {
        "DATA_POINT_DYNAMIC_HEARTRATE": "动态心率",
        "DATA_POINT_REST_HEARTRATE": "静息心率",
        "DATA_POINT_NEW_REST_HEARTRATE": "新版静息心率",
        "PROFESSIONAL_SLEEP_SHALLOW": "浅睡",
        "PROFESSIONAL_SLEEP_DEEP": "深睡",
        "PROFESSIONAL_SLEEP_DREAM": "快速眼动睡眠",
        "PROFESSIONAL_SLEEP_WAKE": "清醒",
        "STRESS_DATA": "压力测量",
        "HEART_RATE_VARIABILITY": "HRV RMSSD",
    }
    for item in definitions:
        for field in item.get("fields") or []:
            code = field.get("healthType", field.get("statType"))
            name = field.get("name")
            if code is not None and name:
                names[str(code)] = name
            if name:
                names[str(name)] = name
    return names


def load_client(session: Path) -> h.Client:
    if not session.is_file():
        raise BackfillError(f"未找到会话：{session}")
    client = h.Client(session)
    log("正在校验华为会话…")
    client.ready()
    log("会话校验通过。")
    return client


def get_targets(client: h.Client, cloud_types: list[int]) -> dict[int, int]:
    targets: dict[int, int] = {}
    keys = list(cloud_types)
    if 1 not in keys:
        keys.append(1)
    for offset in range(0, len(keys), 25):
        chunk = keys[offset : offset + 25]
        response = client.query(
            VERSIONS,
            {"syncKeys": [{"type": value, "dataType": 2} for value in chunk]},
        )
        for item in response.get("versions", []):
            try:
                targets[int(item["type"])] = int(item["version"])
            except (KeyError, TypeError, ValueError):
                continue
        log(f"已读取同步目标 {min(offset + 25, len(keys))}/{len(keys)}。")
        time.sleep(0.1)
    return targets


def ms_value(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number >= 946684800000 and number <= 4102444800000:
        return number
    if number >= 946684800 and number <= 4102444800:
        return number * 1000
    return None


def record_day(row: dict[str, Any]) -> int | None:
    value = row.get("recordDay")
    try:
        number = int(value)
        if 19000101 <= number <= 21001231:
            return number
    except (TypeError, ValueError):
        pass
    for key in ("startTime", "endTime"):
        stamp = ms_value(row.get(key))
        if stamp is not None:
            return int(dt.datetime.fromtimestamp(stamp / 1000, ZONE).strftime("%Y%m%d"))
    for key in ("bedTime", "fallAsleepTime", "risingTime", "wakeupTime"):
        stamp = ms_value(row.get(key))
        if stamp is not None:
            return int(dt.datetime.fromtimestamp(stamp / 1000, ZONE).strftime("%Y%m%d"))
    return None


def day_text(value: int | None) -> str | None:
    if not value:
        return None
    raw = str(value)
    return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"


def bounds_dates(rows: Iterable[dict[str, Any]]) -> tuple[str | None, str | None]:
    days = [record_day(row) for row in rows]
    values = [value for value in days if value]
    if not values:
        return None, None
    return day_text(min(values)), day_text(max(values))


def checkpoint_path(output: Path, cloud_type: int) -> Path:
    return output / "checkpoints" / f"cloud-{cloud_type}.json"


def load_checkpoint(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def auth_or_rate_limit(error: Exception) -> bool:
    text = str(error)
    return any(code in text for code in ("HTTP 401", "HTTP 403", "HTTP 429"))


def unsupported_response(error: Exception) -> bool:
    return "resultCode=1001" in str(error)


class RequestBudget:
    def __init__(self, maximum: int = 0):
        self.maximum = maximum
        self.count = 0

    def tick(self) -> None:
        if self.maximum and self.count >= self.maximum:
            raise PauseBackfill(f"达到本次请求上限 {self.maximum}")
        self.count += 1


def query_with_retry(
    client: h.Client,
    path: str,
    params: dict[str, Any],
    budget: RequestBudget,
    attempts: int = 4,
) -> dict[str, Any]:
    for attempt in range(1, attempts + 1):
        budget.tick()
        try:
            return client.query(path, params)
        except h.HealthError as error:
            if auth_or_rate_limit(error):
                raise StopBackfill(str(error)) from None
            if unsupported_response(error):
                raise
            if attempt == attempts:
                raise
            delay = min(20, 2 ** attempt)
            log(f"请求暂时失败，{delay} 秒后重试（{attempt}/{attempts - 1}）：{path}")
            time.sleep(delay)
    raise BackfillError("请求重试状态异常")


def page_file(output: Path, cloud_type: int, cursor: int) -> Path:
    return output / "raw" / f"cloud-{cloud_type}" / f"{cursor:013d}.json.gz"


def scan_cloud_group(
    client: h.Client,
    output: Path,
    group: dict[str, Any],
    target: int | None,
    budget: RequestBudget,
    max_pages: int = 0,
) -> dict[str, Any]:
    cloud_type = int(group["cloudType"])
    path = checkpoint_path(output, cloud_type)
    state = load_checkpoint(path)
    if not state:
        state = {
            "cloudType": cloud_type,
            "category": int(group["category"]),
            "endpoint": group["endpoint"],
            "target": target,
            "cursor": 0,
            "pages": 0,
            "records": 0,
            "deletions": 0,
            "firstDate": None,
            "lastDate": None,
            "status": "pending",
            "complete": False,
            "reason": None,
            "lastError": None,
            "updatedAt": iso_now(),
        }
    if target is None:
        state.update(status="no_target", complete=False, reason="同步目标未返回", updatedAt=iso_now())
        write_json_atomic(path, state)
        return state
    previous_target = state.get("target")
    state["target"] = target
    state["category"] = int(group["category"])
    state["endpoint"] = group["endpoint"]
    if state.get("complete") and int(previous_target or 0) >= target:
        return state
    if previous_target is not None and target < int(previous_target):
        raise BackfillError(f"云端同步目标从 {previous_target} 回退到 {target}，停止以避免混入旧快照")
    state["complete"] = False
    state["status"] = "in_progress"
    state["reason"] = None
    state["lastError"] = None
    cursor = int(state.get("cursor") or 0)
    pages_this_run = 0
    if target <= 0:
        state.update(status="empty", complete=True, reason="同步目标为0", updatedAt=iso_now())
        write_json_atomic(path, state)
        return state

    log(
        f"扫描云端类型 {cloud_type}（{group['types'][0]['name']}，"
        f"{len(group['types'])} 个映射类型）…"
    )
    while cursor < target:
        if max_pages and pages_this_run >= max_pages:
            state.update(
                status="partial",
                complete=False,
                reason=f"达到本次每类型页数上限 {max_pages}",
                updatedAt=iso_now(),
            )
            write_json_atomic(path, state)
            break
        file = page_file(output, cloud_type, cursor)
        if file.is_file():
            page = read_gzip_json(file)
            response = page["response"]
        else:
            params: dict[str, Any] = {
                "type": cloud_type,
                "dataType": 2,
                "version": cursor,
            }
            if int(group["category"]) == 2:
                params["dataSource"] = 2
            else:
                params["deviceCode"] = 0
            if int(group["category"]) == 1:
                params["subTypes"] = []
            try:
                response = query_with_retry(client, group["endpoint"], params, budget)
            except h.HealthError as error:
                if unsupported_response(error) and not state["pages"]:
                    state.update(
                        status="unsupported",
                        complete=False,
                        reason="云端返回1001，当前类型不能通过该接口读取",
                        lastError=str(error),
                        updatedAt=iso_now(),
                    )
                    write_json_atomic(path, state)
                    log(f"类型 {cloud_type} 返回1001，标记为不可读取。")
                    return state
                state.update(
                    status="error",
                    complete=False,
                    reason="请求失败",
                    lastError=str(error),
                    updatedAt=iso_now(),
                )
                write_json_atomic(path, state)
                raise
            page = {
                "kind": "cloud",
                "cloudType": cloud_type,
                "category": int(group["category"]),
                "endpoint": group["endpoint"],
                "requestedAt": iso_now(),
                "request": params,
                "response": response,
            }
            write_gzip_json_atomic(file, page)
        rows = upstream.records(response)
        deleted = [row for row in (response.get("deleteInfos") or []) if isinstance(row, dict)]
        first_date, last_date = bounds_dates(rows)
        state["pages"] = int(state.get("pages") or 0) + 1
        state["records"] = int(state.get("records") or 0) + len(rows)
        state["deletions"] = int(state.get("deletions") or 0) + len(deleted)
        if first_date and (not state.get("firstDate") or first_date < state["firstDate"]):
            state["firstDate"] = first_date
        if last_date and (not state.get("lastDate") or last_date > state["lastDate"]):
            state["lastDate"] = last_date
        next_cursor = int(response.get("currentVersion") or 0)
        state["cursor"] = next_cursor
        state["updatedAt"] = iso_now()
        pages_this_run += 1
        if next_cursor >= target:
            state.update(
                status="data" if state["records"] else "empty",
                complete=True,
                reason=None,
                updatedAt=iso_now(),
            )
            write_json_atomic(path, state)
            break
        if next_cursor <= cursor:
            state.update(
                status="partial",
                complete=False,
                reason="分页游标停滞或云端目标版本缺失",
                updatedAt=iso_now(),
            )
            write_json_atomic(path, state)
            break
        cursor = next_cursor
        if pages_this_run <= 3 or pages_this_run % 10 == 0:
            log(
                f"类型 {cloud_type} 已扫描 {state['pages']} 页，"
                f"本类型累计 {state['records']} 条，游标继续推进。"
            )
        write_json_atomic(path, state)
        time.sleep(0.12)
    if not state.get("complete"):
        state["updatedAt"] = iso_now()
        write_json_atomic(path, state)
    log(
        f"类型 {cloud_type} 本轮结束：状态 {state.get('status')}，"
        f"{state.get('records', 0)} 条，{state.get('pages', 0)} 页。"
    )
    return state


def scan_activity_segments(
    client: h.Client,
    output: Path,
    target: int | None,
    budget: RequestBudget,
    max_pages: int = 0,
) -> dict[str, Any]:
    group = {
        "cloudType": 1,
        "category": 1,
        "endpoint": SPORT_VERSION,
        "types": [{"typeId": 1, "name": "ACTIVITY_SEGMENTS", "subTypes": [], "fields": []}],
    }
    path = checkpoint_path(output, 1)
    saved_endpoint = load_checkpoint(path).get("endpoint")
    if saved_endpoint and saved_endpoint != SPORT_VERSION:
        raise BackfillError("活动片段 checkpoint 指向其他接口")
    # Use the common scanner shape but with the sport-specific request parameters.
    state = load_checkpoint(path)
    if not state:
        state = {
            "cloudType": 1,
            "category": 1,
            "endpoint": SPORT_VERSION,
            "target": target,
            "cursor": 0,
            "pages": 0,
            "records": 0,
            "deletions": 0,
            "firstDate": None,
            "lastDate": None,
            "status": "pending",
            "complete": False,
            "reason": None,
            "lastError": None,
            "updatedAt": iso_now(),
        }
    if target is None:
        state.update(status="no_target", complete=False, reason="同步目标未返回", updatedAt=iso_now())
        write_json_atomic(path, state)
        return state
    state["target"] = target
    if state.get("complete") and int(state.get("cursor") or 0) >= target:
        return state
    state.update(status="in_progress", complete=False, reason=None, lastError=None)
    cursor = int(state.get("cursor") or 0)
    pages_this_run = 0
    log("扫描活动片段历史…")
    while cursor < target:
        if max_pages and pages_this_run >= max_pages:
            state.update(
                status="partial",
                complete=False,
                reason=f"达到本次每类型页数上限 {max_pages}",
                updatedAt=iso_now(),
            )
            write_json_atomic(path, state)
            break
        file = page_file(output, 1, cursor)
        if file.is_file():
            page = read_gzip_json(file)
            response = page["response"]
        else:
            params = {"dataType": 2, "deviceCode": 0, "version": cursor}
            response = query_with_retry(client, SPORT_VERSION, params, budget)
            page = {
                "kind": "cloud",
                "cloudType": 1,
                "category": 1,
                "endpoint": SPORT_VERSION,
                "requestedAt": iso_now(),
                "request": params,
                "response": response,
            }
            write_gzip_json_atomic(file, page)
        rows = upstream.records(response)
        deleted = [row for row in (response.get("deleteInfos") or []) if isinstance(row, dict)]
        first_date, last_date = bounds_dates(rows)
        state["pages"] = int(state.get("pages") or 0) + 1
        state["records"] = int(state.get("records") or 0) + len(rows)
        state["deletions"] = int(state.get("deletions") or 0) + len(deleted)
        if first_date and (not state.get("firstDate") or first_date < state["firstDate"]):
            state["firstDate"] = first_date
        if last_date and (not state.get("lastDate") or last_date > state["lastDate"]):
            state["lastDate"] = last_date
        next_cursor = int(response.get("currentVersion") or 0)
        state["cursor"] = next_cursor
        state["updatedAt"] = iso_now()
        pages_this_run += 1
        if next_cursor >= target:
            state.update(
                status="data" if state["records"] else "empty",
                complete=True,
                reason=None,
                updatedAt=iso_now(),
            )
            write_json_atomic(path, state)
            break
        if next_cursor <= cursor:
            state.update(
                status="partial",
                complete=False,
                reason="分页游标停滞或云端目标版本缺失",
                updatedAt=iso_now(),
            )
            write_json_atomic(path, state)
            break
        cursor = next_cursor
        write_json_atomic(path, state)
        time.sleep(0.12)
    if not state.get("complete"):
        write_json_atomic(path, state)
    log(
        f"活动片段本轮结束：状态 {state.get('status')}，"
        f"{state.get('records', 0)} 条，{state.get('pages', 0)} 页。"
    )
    return state


def date_windows(start: dt.date, end: dt.date, days: int) -> Iterator[tuple[dt.date, dt.date]]:
    cursor = start
    while cursor <= end:
        stop = min(end, cursor + dt.timedelta(days=days - 1))
        yield cursor, stop
        cursor = stop + dt.timedelta(days=1)


def split_marker(output: Path, endpoint: str, start: dt.date, end: dt.date) -> Path:
    return (
        output
        / "checkpoints"
        / "splits"
        / f"{endpoint}-{start.isoformat()}-{end.isoformat()}.json"
    )


def daily_page_file(
    output: Path, endpoint: str, start: dt.date, end: dt.date
) -> Path:
    return (
        output
        / "raw"
        / "daily"
        / endpoint
        / f"{start.isoformat()}_{end.isoformat()}.json.gz"
    )


def aggregate_container_rows(response: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    rows: list[tuple[str, dict[str, Any]]] = []
    for key in STAT_CONTAINERS:
        group = response.get(key)
        if isinstance(group, list):
            rows.extend((key, row) for row in group if isinstance(row, dict))
        elif isinstance(group, dict):
            for nested_key, nested_rows in group.items():
                if isinstance(nested_rows, list):
                    rows.extend((f"{key}.{nested_key}", row) for row in nested_rows if isinstance(row, dict))
                elif key == "data" and isinstance(nested_rows, dict):
                    rows.append((f"{key}.{nested_key}", nested_rows))
    return rows


def scan_date_endpoint(
    client: h.Client,
    output: Path,
    name: str,
    spec: dict[str, Any],
    start_date: dt.date,
    end_date: dt.date,
    budget: RequestBudget,
    *,
    split_on_unsupported: bool = True,
) -> dict[str, Any]:
    state_path = output / "checkpoints" / f"daily-{name}.json"
    state = load_checkpoint(state_path)
    state.setdefault("endpoint", name)
    state.setdefault("path", spec["path"])
    state.setdefault("files", {})
    state.setdefault("firstDate", None)
    state.setdefault("lastDate", None)
    state.setdefault("records", 0)
    state.setdefault("pages", 0)
    state["status"] = "in_progress"
    state["updatedAt"] = iso_now()

    def record_file(file: Path, page: dict[str, Any], response: dict[str, Any]) -> None:
        key = file.name
        if key in state["files"]:
            return
        rows = [row for _, row in aggregate_container_rows(response)]
        first_date, last_date = bounds_dates(rows)
        state["files"][key] = {
            "start": page["request"].get("startTime"),
            "end": page["request"].get("endTime"),
            "records": len(rows),
            "firstDate": first_date,
            "lastDate": last_date,
        }
        state["pages"] += 1
        state["records"] += len(rows)
        if first_date and (not state["firstDate"] or first_date < state["firstDate"]):
            state["firstDate"] = first_date
        if last_date and (not state["lastDate"] or last_date > state["lastDate"]):
            state["lastDate"] = last_date
        state["updatedAt"] = iso_now()
        write_json_atomic(state_path, state)

    def scan_window(block_start: dt.date, block_end: dt.date) -> None:
        marker = split_marker(output, name, block_start, block_end)
        if marker.is_file():
            return
        file = daily_page_file(output, name, block_start, block_end)
        if file.is_file():
            page = read_gzip_json(file)
            record_file(file, page, page["response"])
            return
        params = spec["params"](block_start, block_end)
        try:
            response = query_with_retry(client, spec["path"], params, budget)
        except h.HealthError as error:
            span = (block_end - block_start).days + 1
            if split_on_unsupported and unsupported_response(error) and span > 1:
                midpoint = block_start + dt.timedelta(days=span // 2 - 1)
                left_end = min(midpoint, block_end)
                right_start = left_end + dt.timedelta(days=1)
                log(
                    f"{name} 拒绝 {block_start} 至 {block_end} 的跨度，"
                    "自动拆成更小时间段重试。"
                )
                scan_window(block_start, left_end)
                if right_start <= block_end:
                    scan_window(right_start, block_end)
                write_json_atomic(
                    marker,
                    {
                        "start": block_start.isoformat(),
                        "end": block_end.isoformat(),
                        "reason": "resultCode=1001，已拆分为更小范围",
                    },
                )
                return
            raise
        page = {
            "kind": "daily",
            "endpoint": name,
            "path": spec["path"],
            "requestedAt": iso_now(),
            "request": params,
            "response": response,
        }
        write_gzip_json_atomic(file, page)
        record_file(file, page, response)
        time.sleep(0.12)

    windows = list(date_windows(start_date, end_date, int(spec["days"])))
    for index, (block_start, block_end) in enumerate(windows, start=1):
        scan_window(block_start, block_end)
        if index <= 2 or index % 12 == 0:
            log(f"{name} 已处理 {index}/{len(windows)} 个时间段。")
    state["status"] = "complete"
    state["complete"] = True
    state["updatedAt"] = iso_now()
    write_json_atomic(state_path, state)
    log(f"{name} 历史汇总读取完成：{state['records']} 条，{state['pages']} 个响应页。")
    return state


DB_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA temp_store=MEMORY;

CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS type_lookup (
    cloud_type INTEGER NOT NULL,
    type_id INTEGER NOT NULL,
    type_name TEXT NOT NULL,
    subtype INTEGER NOT NULL DEFAULT -1,
    category INTEGER,
    PRIMARY KEY (cloud_type, type_id, subtype)
);

CREATE TABLE IF NOT EXISTS data_records (
    record_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    cloud_type INTEGER,
    category INTEGER,
    type_id INTEGER,
    type_name TEXT,
    sub_type INTEGER,
    data_id TEXT,
    record_id TEXT,
    start_ms INTEGER,
    end_ms INTEGER,
    record_day INTEGER,
    version INTEGER,
    device_code TEXT,
    payload_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    imported_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_source_day
    ON data_records(source, record_day);
CREATE INDEX IF NOT EXISTS idx_records_type_day
    ON data_records(type_id, record_day);
CREATE INDEX IF NOT EXISTS idx_records_time
    ON data_records(start_ms, end_ms);

CREATE TABLE IF NOT EXISTS time_series_points (
    record_key TEXT NOT NULL,
    point_index INTEGER NOT NULL,
    source TEXT NOT NULL,
    cloud_type INTEGER,
    type_id INTEGER,
    key TEXT,
    key_name TEXT,
    start_ms INTEGER,
    end_ms INTEGER,
    record_day INTEGER,
    value_num REAL,
    value_text TEXT,
    value_json TEXT,
    unit TEXT,
    PRIMARY KEY (record_key, point_index)
);
CREATE INDEX IF NOT EXISTS idx_points_type_day
    ON time_series_points(type_id, record_day);
CREATE INDEX IF NOT EXISTS idx_points_key_day
    ON time_series_points(key, record_day);

CREATE TABLE IF NOT EXISTS deletion_events (
    deletion_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    cloud_type INTEGER,
    sub_type INTEGER,
    data_id TEXT,
    record_id TEXT,
    version INTEGER,
    payload_json TEXT NOT NULL,
    imported_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_activity (
    record_key TEXT PRIMARY KEY,
    record_day INTEGER NOT NULL,
    data_source INTEGER,
    device_code TEXT,
    data_id TEXT,
    steps INTEGER,
    distance_m REAL,
    calorie_cal REAL,
    calorie_kcal REAL,
    altitude_m REAL,
    floor REAL,
    duration_min REAL,
    count INTEGER,
    walk_steps INTEGER,
    run_steps INTEGER,
    climb_steps INTEGER,
    walk_calories_cal REAL,
    run_calories_cal REAL,
    climb_calories_cal REAL,
    cycle_calories_cal REAL,
    swim_calories_cal REAL,
    walk_distance_m REAL,
    run_distance_m REAL,
    climb_distance_m REAL,
    cycle_distance_m REAL,
    swim_distance_m REAL,
    walk_duration_min REAL,
    run_duration_min REAL,
    climb_duration_min REAL,
    cycle_duration_min REAL,
    swim_duration_min REAL,
    mid_high_intensity_min REAL,
    active_hours REAL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_activity_day
    ON daily_activity(record_day);

CREATE TABLE IF NOT EXISTS daily_health (
    record_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    record_day INTEGER,
    data_source INTEGER,
    device_code TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_health_kind_day
    ON daily_health(kind, record_day);

CREATE TABLE IF NOT EXISTS body_measurements (
    record_key TEXT PRIMARY KEY,
    record_day INTEGER,
    start_ms INTEGER,
    weight_kg REAL,
    body_fat_pct REAL,
    bmi REAL,
    height_cm REAL,
    muscle_mass_kg REAL,
    basal_metabolism REAL,
    visceral_fat_level REAL,
    body_age REAL,
    body_score REAL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_body_day
    ON body_measurements(record_day);

CREATE TABLE IF NOT EXISTS sleep_sessions (
    record_key TEXT PRIMARY KEY,
    type_id INTEGER,
    start_ms INTEGER,
    end_ms INTEGER,
    end_day INTEGER,
    duration_min REAL,
    time_in_bed_min REAL,
    sleep_minutes REAL,
    sleep_score REAL,
    latency_min REAL,
    efficiency_pct REAL,
    deep_min REAL,
    light_min REAL,
    rem_min REAL,
    wake_min REAL,
    wake_count REAL,
    turnover_count REAL,
    min_hr REAL,
    max_hr REAL,
    min_spo2 REAL,
    max_spo2 REAL,
    rdi REAL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sleep_end_day
    ON sleep_sessions(end_day);

CREATE TABLE IF NOT EXISTS workout_segments (
    record_key TEXT PRIMARY KEY,
    sport_type INTEGER,
    device_code TEXT,
    start_ms INTEGER,
    end_ms INTEGER,
    start_day INTEGER,
    duration_min REAL,
    steps REAL,
    distance_m REAL,
    calories_kcal REAL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workout_segments_time
    ON workout_segments(sport_type, start_ms);

CREATE TABLE IF NOT EXISTS workout_sessions (
    session_key TEXT PRIMARY KEY,
    sport_type INTEGER,
    device_code TEXT,
    start_ms INTEGER,
    end_ms INTEGER,
    start_day INTEGER,
    duration_min REAL,
    steps REAL,
    distance_m REAL,
    calories_kcal REAL,
    segment_count INTEGER,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workout_sessions_day
    ON workout_sessions(start_day);

CREATE TABLE IF NOT EXISTS daily_features (
    day INTEGER PRIMARY KEY,
    steps INTEGER,
    distance_km REAL,
    active_calories_kcal REAL,
    floors REAL,
    activity_minutes REAL,
    active_hours REAL,
    mid_high_intensity_min REAL,
    hr_min REAL,
    hr_max REAL,
    hr_avg REAL,
    hr_samples INTEGER,
    resting_hr REAL,
    stress_min REAL,
    stress_max REAL,
    stress_avg REAL,
    stress_samples INTEGER,
    spo2_min REAL,
    spo2_max REAL,
    spo2_avg REAL,
    spo2_samples INTEGER,
    sleep_minutes REAL,
    sleep_score REAL,
    sleep_deep_minutes REAL,
    sleep_efficiency_pct REAL,
    weight_kg REAL,
    body_fat_pct REAL,
    bmi REAL,
    height_cm REAL,
    workout_count INTEGER,
    workout_minutes REAL,
    updated_at TEXT NOT NULL
);

CREATE VIEW IF NOT EXISTS v_daily_features AS
SELECT
    substr(printf('%08d', day), 1, 4) || '-' ||
    substr(printf('%08d', day), 5, 2) || '-' ||
    substr(printf('%08d', day), 7, 2) AS date,
    *
FROM daily_features;

CREATE VIEW IF NOT EXISTS sleep_stage_intervals AS
SELECT
    record_key,
    key,
    key_name,
    start_ms,
    end_ms,
    record_day,
    CASE
        WHEN key = 'PROFESSIONAL_SLEEP_DEEP' THEN 'deep'
        WHEN key = 'PROFESSIONAL_SLEEP_SHALLOW' THEN 'light'
        WHEN key = 'PROFESSIONAL_SLEEP_DREAM' THEN 'rem'
        WHEN key = 'PROFESSIONAL_SLEEP_WAKE' THEN 'wake'
        ELSE NULL
    END AS stage
FROM time_series_points
WHERE type_id = 9;
"""


def normalize_id(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in {"", "0", "None", "null"} else text


def numeric(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith(("{", "[")):
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def point_value(value: Any) -> tuple[float | None, str | None, str | None]:
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            for key in ("score", "avgSaturation", "bodyWeight", "heartRate", "value"):
                number = numeric(parsed.get(key))
                if number is not None:
                    return number, None, json_text(parsed)
            numbers = [
                numeric(nested)
                for key, nested in parsed.items()
                if key not in {"accFlag", "calibFlag", "ppgFlag", "grade", "measureType"}
            ]
            numbers = [number for number in numbers if number is not None]
            if len(numbers) == 1:
                return numbers[0], None, json_text(parsed)
            return None, None, json_text(parsed)
        if isinstance(parsed, list):
            return None, None, json_text(parsed)
    number = numeric(value)
    if number is not None:
        return number, str(value), None
    if isinstance(value, (dict, list)):
        return None, None, json_text(value)
    if value is None:
        return None, None, None
    return None, str(value), None


def resolve_record_type(
    group: dict[str, Any] | None, row: dict[str, Any]
) -> tuple[int | None, str | None, int | None]:
    sub_type = None
    try:
        sub_type = int(row["subType"])
    except (KeyError, TypeError, ValueError):
        pass
    if group:
        mapped = group["subTypeMap"].get(sub_type) if sub_type is not None else None
        if mapped:
            return int(mapped["typeId"]), str(mapped["name"]), sub_type
        types = group["types"]
        if len(types) == 1:
            only = types[0]
            return int(only["typeId"]), str(only["name"]), sub_type
        try:
            row_type = int(row["type"])
        except (KeyError, TypeError, ValueError):
            row_type = None
        if row_type is not None:
            for item in types:
                if int(item["typeId"]) == row_type:
                    return row_type, str(item["name"]), sub_type
        return None, f"CLOUD_{group['cloudType']}", sub_type
    try:
        type_id = int(row["type"])
    except (KeyError, TypeError, ValueError):
        type_id = None
    return type_id, None, sub_type


def stable_record_key(
    source: str,
    row: dict[str, Any],
    *,
    kind: str | None = None,
) -> str:
    record_id = normalize_id(row.get("recordId"))
    data_id = normalize_id(row.get("dataId"))
    if source.startswith(("daily:", "time:")):
        parts = [
            kind or "",
            str(record_day(row) or ""),
            normalize_id(row.get("dataSource")),
            normalize_id(row.get("deviceCode")),
            normalize_id(row.get("sportType")),
            record_id or data_id,
            str(ms_value(row.get("startTime")) or ""),
            str(ms_value(row.get("endTime")) or ""),
        ]
        identity = "|".join(parts)
    elif record_id:
        identity = f"rid:{record_id}"
    elif data_id:
        identity = f"did:{data_id}"
    else:
        digest = hashlib.sha1(json_text(row).encode("utf-8")).hexdigest()
        identity = f"hash:{digest}"
    return f"{source}|{identity}"


def connect_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=60)
    connection.executescript(DB_SCHEMA)
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(sleep_sessions)").fetchall()
    }
    for name in ("duration_min", "time_in_bed_min", "sleep_minutes", "light_min", "rem_min", "wake_min"):
        if name not in columns:
            connection.execute(f"ALTER TABLE sleep_sessions ADD COLUMN {name} REAL")
    connection.execute(
        "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
        ("source", SOURCE_LABEL),
    )
    connection.commit()
    return connection


def populate_type_lookup(connection: sqlite3.Connection, plan: dict[int, dict[str, Any]]) -> None:
    rows = []
    for cloud_type, group in plan.items():
        for item in group["types"]:
            sub_types = item["subTypes"] or [-1]
            for sub_type in sub_types:
                rows.append(
                    (
                        int(cloud_type),
                        int(item["typeId"]),
                        str(item["name"]),
                        int(sub_type),
                        int(group["category"]),
                    )
                )
    connection.executemany(
        """
        INSERT OR REPLACE INTO type_lookup(cloud_type, type_id, type_name, subtype, category)
        VALUES (?, ?, ?, ?, ?)
        """,
        rows,
    )


def upsert_data_record(
    connection: sqlite3.Connection,
    *,
    source: str,
    row: dict[str, Any],
    kind: str | None,
    cloud_type: int | None,
    category: int | None,
    type_id: int | None,
    type_name: str | None,
    sub_type: int | None,
) -> str:
    key = stable_record_key(source, row, kind=kind)
    payload = json_text(row)
    content_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    start = ms_value(row.get("startTime"))
    end = ms_value(row.get("endTime"))
    day = record_day(row)
    version = None
    try:
        version = int(row["version"])
    except (KeyError, TypeError, ValueError):
        pass
    connection.execute(
        """
        INSERT INTO data_records(
            record_key, source, cloud_type, category, type_id, type_name, sub_type,
            data_id, record_id, start_ms, end_ms, record_day, version, device_code,
            payload_json, content_hash, imported_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(record_key) DO UPDATE SET
            cloud_type=excluded.cloud_type,
            category=excluded.category,
            type_id=excluded.type_id,
            type_name=excluded.type_name,
            sub_type=excluded.sub_type,
            data_id=excluded.data_id,
            record_id=excluded.record_id,
            start_ms=excluded.start_ms,
            end_ms=excluded.end_ms,
            record_day=excluded.record_day,
            version=excluded.version,
            device_code=excluded.device_code,
            payload_json=excluded.payload_json,
            content_hash=excluded.content_hash,
            imported_at=excluded.imported_at
        """,
        (
            key,
            source,
            cloud_type,
            category,
            type_id,
            type_name,
            sub_type,
            normalize_id(row.get("dataId")) or None,
            normalize_id(row.get("recordId")) or None,
            start,
            end,
            day,
            version,
            normalize_id(row.get("deviceCode")) or None,
            payload,
            content_hash,
            iso_now(),
        ),
    )
    points = row.get("samplePoints")
    if isinstance(points, list):
        connection.execute("DELETE FROM time_series_points WHERE record_key = ?", (key,))
        for index, point in enumerate(points):
            if not isinstance(point, dict):
                continue
            key_text = str(point.get("key") or "")
            key_name = KEY_NAMES.get(key_text, key_text or None)
            number, text, nested = point_value(point.get("value"))
            point_start = ms_value(point.get("startTime")) or start
            point_end = ms_value(point.get("endTime")) or end
            point_day = (
                int(dt.datetime.fromtimestamp(point_start / 1000, ZONE).strftime("%Y%m%d"))
                if point_start
                else day
            )
            connection.execute(
                """
                INSERT OR REPLACE INTO time_series_points(
                    record_key, point_index, source, cloud_type, type_id, key, key_name,
                    start_ms, end_ms, record_day, value_num, value_text, value_json, unit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    index,
                    source,
                    cloud_type,
                    type_id,
                    key_text or None,
                    key_name,
                    point_start,
                    point_end,
                    point_day,
                    number,
                    text,
                    nested,
                    str(point.get("unit")) if point.get("unit") is not None else None,
                ),
            )
    return key


def insert_deletions(
    connection: sqlite3.Connection,
    *,
    source: str,
    cloud_type: int | None,
    rows: Iterable[dict[str, Any]],
) -> None:
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = hashlib.sha1(f"{source}|{json_text(row)}".encode("utf-8")).hexdigest()
        version = None
        try:
            version = int(row["version"])
        except (KeyError, TypeError, ValueError):
            pass
        sub_type = None
        try:
            sub_type = int(row["subType"])
        except (KeyError, TypeError, ValueError):
            pass
        connection.execute(
            """
            INSERT OR REPLACE INTO deletion_events(
                deletion_key, source, cloud_type, sub_type, data_id, record_id,
                version, payload_json, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key,
                source,
                cloud_type,
                sub_type,
                normalize_id(row.get("dataId")) or None,
                normalize_id(row.get("recordId")) or None,
                version,
                json_text(row),
                iso_now(),
            ),
        )


def point_map(row: dict[str, Any]) -> dict[str, float]:
    values: dict[str, float] = {}

    def flatten(prefix: str, value: Any) -> None:
        if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
            try:
                value = json.loads(value)
            except ValueError:
                return
        if isinstance(value, dict):
            for key, nested in value.items():
                flatten(str(key), nested)
            return
        number = numeric(value)
        if number is None:
            return
        values[prefix] = number
        if prefix in KEY_NAMES:
            values[KEY_NAMES[prefix]] = number

    for point in row.get("samplePoints") or []:
        if not isinstance(point, dict):
            continue
        key = str(point.get("key") or "")
        key_name = KEY_NAMES.get(key, key)
        if key:
            flatten(key, point.get("value"))
        if key_name:
            flatten(key_name, point.get("value"))
    return values


def upsert_body_measurement(
    connection: sqlite3.Connection, record_key: str, row: dict[str, Any]
) -> None:
    values = point_map(row)
    fields = {
        "bodyWeight": values.get("bodyWeight", values.get("2004")),
        "bodyFatRate": values.get("bodyFatRate", values.get("2001")),
        "bmi": values.get("bmi", values.get("2022")),
        "height": values.get("height", values.get("2056")),
        "muscleMass": values.get("muscleMass", values.get("2023")),
        "basalMetabolism": values.get("basalMetabolism", values.get("2024")),
        "visceralFatLevel": values.get("visceralFatLevel", values.get("2026")),
        "bodyAge": values.get("bodyAge", values.get("2030")),
        "bodyScore": values.get("bodyScore", values.get("2029")),
    }
    if not any(value is not None for value in fields.values()):
        return
    connection.execute(
        """
        INSERT OR REPLACE INTO body_measurements(
            record_key, record_day, start_ms, weight_kg, body_fat_pct, bmi,
            height_cm, muscle_mass_kg, basal_metabolism, visceral_fat_level,
            body_age, body_score, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record_key,
            record_day(row),
            ms_value(row.get("startTime")),
            fields["bodyWeight"],
            fields["bodyFatRate"],
            fields["bmi"],
            fields["height"],
            fields["muscleMass"],
            fields["basalMetabolism"],
            fields["visceralFatLevel"],
            fields["bodyAge"],
            fields["bodyScore"],
            json_text(row),
        ),
    )


def upsert_sleep_session(
    connection: sqlite3.Connection,
    record_key: str,
    row: dict[str, Any],
    type_id: int | None,
) -> None:
    summary = row.get("summaryData")
    if isinstance(summary, str) and summary.lstrip().startswith("{"):
        try:
            summary = json.loads(summary)
        except ValueError:
            summary = None
    if not isinstance(summary, dict):
        return
    start = ms_value(row.get("startTime"))
    end = ms_value(row.get("endTime"))
    if start is None:
        start = ms_value(summary.get("bedTime"))
    if end is None:
        end = ms_value(summary.get("risingTime"))
    if end is None:
        end_day = record_day(row)
    else:
        end_day = int(dt.datetime.fromtimestamp(end / 1000, ZONE).strftime("%Y%m%d"))
    duration = (end - start) / 60000 if start is not None and end is not None else None
    connection.execute(
        """
        INSERT OR REPLACE INTO sleep_sessions(
            record_key, type_id, start_ms, end_ms, end_day, duration_min,
            time_in_bed_min, sleep_minutes, sleep_score, latency_min,
            efficiency_pct, deep_min, light_min, rem_min, wake_min,
            wake_count, turnover_count, min_hr, max_hr, min_spo2, max_spo2,
            rdi, payload_json
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        (
            record_key,
            type_id,
            start,
            end,
            end_day,
            duration,
            duration,
            duration,
            numeric(summary.get("sleepScore")),
            numeric(summary.get("sleepLatency")),
            numeric(summary.get("sleepEfficiency")),
            numeric(summary.get("deepPart")),
            None,
            None,
            None,
            numeric(summary.get("wakeCount")),
            numeric(summary.get("turnOverCount")),
            numeric(summary.get("minHeartrate")),
            numeric(summary.get("maxHeartrate")),
            numeric(summary.get("minOxygenSaturation")),
            numeric(summary.get("maxOxygenSaturation")),
            numeric(summary.get("rdi")),
            json_text(summary),
        ),
    )


def rebuild_sleep_sessions(connection: sqlite3.Connection) -> None:
    connection.execute("DELETE FROM sleep_sessions")
    summary_rows = connection.execute(
        """
        SELECT record_key, payload_json
        FROM data_records
        WHERE type_id = 700013
        ORDER BY start_ms
        """
    ).fetchall()
    for record_key, payload_json in summary_rows:
        try:
            row = json.loads(payload_json)
        except (TypeError, ValueError):
            continue
        upsert_sleep_session(connection, record_key, row, 700013)

    stage_rows = connection.execute(
        """
        SELECT record_key, start_ms, end_ms, payload_json
        FROM data_records
        WHERE type_id = 9 AND start_ms IS NOT NULL AND end_ms IS NOT NULL
        ORDER BY start_ms
        """
    ).fetchall()
    stage_names = {
        "PROFESSIONAL_SLEEP_DEEP": "deep",
        "PROFESSIONAL_SLEEP_SHALLOW": "light",
        "PROFESSIONAL_SLEEP_DREAM": "rem",
        "PROFESSIONAL_SLEEP_WAKE": "wake",
    }
    stages: list[dict[str, Any]] = []
    for record_key, start_ms, end_ms, payload_json in stage_rows:
        if end_ms is None or start_ms is None or end_ms <= start_ms:
            continue
        try:
            payload = json.loads(payload_json)
        except (TypeError, ValueError):
            continue
        points = payload.get("samplePoints") or []
        stage = None
        if points and isinstance(points[0], dict):
            stage = stage_names.get(str(points[0].get("key")))
        if stage is None:
            continue
        stages.append(
            {
                "record_key": record_key,
                "start": int(start_ms),
                "end": int(end_ms),
                "stage": stage,
            }
        )

    sessions: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for stage in stages:
        if current and stage["start"] <= current["end"] + 2 * 60 * 60 * 1000:
            current["end"] = max(current["end"], stage["end"])
            current["durations"][stage["stage"]] += (stage["end"] - stage["start"]) / 60000
            current["segments"] += 1
        else:
            if current:
                sessions.append(current)
            current = {
                "start": stage["start"],
                "end": stage["end"],
                "durations": {"deep": 0.0, "light": 0.0, "rem": 0.0, "wake": 0.0},
                "segments": 1,
            }
    if current:
        sessions.append(current)

    inserted = 0
    for session in sessions:
        start = int(session["start"])
        end = int(session["end"])
        duration = (end - start) / 60000
        if duration < 15:
            continue
        durations = session["durations"]
        sleep_minutes = durations["deep"] + durations["light"] + durations["rem"]
        if sleep_minutes <= 0:
            sleep_minutes = duration
        end_day = int(dt.datetime.fromtimestamp(end / 1000, ZONE).strftime("%Y%m%d"))
        session_key = "stage9|" + hashlib.sha1(f"{start}|{end}".encode("utf-8")).hexdigest()
        payload = {
            "source": "PROFESSIONAL_SLEEP stage aggregation",
            "startTime": start,
            "endTime": end,
            "segments": session["segments"],
            "stageMinutes": {
                key: round(value, 2) for key, value in durations.items()
            },
        }
        connection.execute(
            """
            INSERT OR REPLACE INTO sleep_sessions(
                record_key, type_id, start_ms, end_ms, end_day, duration_min,
                time_in_bed_min, sleep_minutes, sleep_score, latency_min,
                efficiency_pct, deep_min, light_min, rem_min, wake_min,
                wake_count, turnover_count, min_hr, max_hr, min_spo2, max_spo2,
                rdi, payload_json
            ) VALUES (
                ?, 9, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?,
                NULL, NULL, NULL, NULL, NULL, NULL, NULL, ?
            )
            """,
            (
                session_key,
                start,
                end,
                end_day,
                duration,
                duration,
                sleep_minutes,
                (sleep_minutes / duration * 100) if duration else None,
                durations["deep"],
                durations["light"],
                durations["rem"],
                durations["wake"],
                json_text(payload),
            ),
        )
        inserted += 1
    connection.commit()
    log(f"睡眠会话已重建：{len(summary_rows)} 条明细摘要，{inserted} 段分期聚合。")


def upsert_workout_segment(
    connection: sqlite3.Connection,
    record_key: str,
    row: dict[str, Any],
) -> None:
    basic_infos = row.get("sportBasicInfos")
    if not isinstance(basic_infos, list):
        return
    basics = [item for item in basic_infos if isinstance(item, dict)]
    if not basics:
        return
    totals = {
        "steps": sum(numeric(item.get("steps")) or 0 for item in basics),
        "distance": sum(numeric(item.get("distance")) or 0 for item in basics),
        "calorie": sum(numeric(item.get("calorie")) or 0 for item in basics),
        "duration": sum(numeric(item.get("duration")) or 0 for item in basics),
    }
    start = ms_value(row.get("startTime"))
    end = ms_value(row.get("endTime"))
    sport_type = None
    try:
        sport_type = int(row["sportType"])
    except (KeyError, TypeError, ValueError):
        pass
    if totals["duration"] <= 0 and start is not None and end is not None:
        totals["duration"] = (end - start) / 60000
    start_day = record_day(row)
    connection.execute(
        """
        INSERT OR REPLACE INTO workout_segments(
            record_key, sport_type, device_code, start_ms, end_ms, start_day,
            duration_min, steps, distance_m, calories_kcal, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record_key,
            sport_type,
            normalize_id(row.get("deviceCode")) or None,
            start,
            end,
            start_day,
            totals["duration"],
            totals["steps"],
            totals["distance"],
            totals["calorie"] / 1000.0,
            json_text(row),
        ),
    )


def upsert_daily_activity(
    connection: sqlite3.Connection,
    record_key: str,
    row: dict[str, Any],
) -> None:
    day = record_day(row)
    if day is None:
        return
    basic = row.get("sportBasicInfo")
    basic = basic if isinstance(basic, dict) else {}
    dimen = row.get("dimenDailyActivity")
    dimen = dimen if isinstance(dimen, dict) else {}
    exercise = row.get("exerciseTimeBasic")
    exercise = exercise if isinstance(exercise, dict) else {}
    active_hour = row.get("activeHourBasic")
    active_hour = active_hour if isinstance(active_hour, dict) else {}
    calorie = numeric(basic.get("calorie"))
    connection.execute(
        """
        INSERT OR REPLACE INTO daily_activity(
            record_key, record_day, data_source, device_code, data_id,
            steps, distance_m, calorie_cal, calorie_kcal, altitude_m, floor,
            duration_min, count, walk_steps, run_steps, climb_steps,
            walk_calories_cal, run_calories_cal, climb_calories_cal,
            cycle_calories_cal, swim_calories_cal,
            walk_distance_m, run_distance_m, climb_distance_m,
            cycle_distance_m, swim_distance_m,
            walk_duration_min, run_duration_min, climb_duration_min,
            cycle_duration_min, swim_duration_min,
            mid_high_intensity_min, active_hours, payload_json
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        (
            record_key,
            day,
            int(row["dataSource"]) if str(row.get("dataSource", "")).isdigit() else None,
            normalize_id(row.get("deviceCode")) or None,
            normalize_id(row.get("dataId")) or None,
            int(numeric(basic.get("steps")) or 0) if basic.get("steps") is not None else None,
            numeric(basic.get("distance")),
            calorie,
            calorie / 1000.0 if calorie is not None else None,
            numeric(basic.get("altitude")),
            numeric(basic.get("floor")),
            numeric(basic.get("duration")),
            int(numeric(basic.get("count")) or 0) if basic.get("count") is not None else None,
            int(numeric(dimen.get("walkSteps")) or 0) if dimen.get("walkSteps") is not None else None,
            int(numeric(dimen.get("runSteps")) or 0) if dimen.get("runSteps") is not None else None,
            int(numeric(dimen.get("climbSteps")) or 0) if dimen.get("climbSteps") is not None else None,
            numeric(dimen.get("walkCalories")),
            numeric(dimen.get("runCalories")),
            numeric(dimen.get("climbCalories")),
            numeric(dimen.get("cycleCalories")),
            numeric(dimen.get("swimCalories")),
            numeric(dimen.get("walkDistances")),
            numeric(dimen.get("runDistances")),
            numeric(dimen.get("climbDistances")),
            numeric(dimen.get("cycleDistances")),
            numeric(dimen.get("swimDistances")),
            numeric(dimen.get("walkDurations")),
            numeric(dimen.get("runDurations")),
            numeric(dimen.get("climbDurations")),
            numeric(dimen.get("cycleDurations")),
            numeric(dimen.get("swimDurations")),
            numeric(exercise.get("totalMidHighIntensity")),
            numeric(active_hour.get("countActiveHour")),
            json_text(row),
        ),
    )


def upsert_daily_health(
    connection: sqlite3.Connection,
    record_key: str,
    kind: str,
    row: dict[str, Any],
) -> None:
    connection.execute(
        """
        INSERT OR REPLACE INTO daily_health(
            record_key, kind, record_day, data_source, device_code, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            record_key,
            kind,
            record_day(row),
            int(row["dataSource"]) if str(row.get("dataSource", "")).isdigit() else None,
            normalize_id(row.get("deviceCode")) or None,
            json_text(row),
        ),
    )


def ingest_cloud_pages(
    connection: sqlite3.Connection,
    output: Path,
    plan: dict[int, dict[str, Any]],
) -> None:
    directories = sorted((output / "raw").glob("cloud-*"))
    total_pages = 0
    total_rows = 0
    for directory in directories:
        try:
            cloud_type = int(directory.name.split("-", 1)[1])
        except (IndexError, ValueError):
            continue
        group = plan.get(cloud_type)
        for file in sorted(directory.glob("*.json.gz")):
            page = read_gzip_json(file)
            response = page.get("response") or {}
            rows = upstream.records(response)
            if not rows and not response.get("deleteInfos"):
                connection.commit()
                total_pages += 1
                continue
            for row in rows:
                type_id, type_name, sub_type = resolve_record_type(group, row)
                source = f"cloud:{cloud_type}"
                key = upsert_data_record(
                    connection,
                    source=source,
                    row=row,
                    kind=None,
                    cloud_type=cloud_type,
                    category=int(group["category"]) if group else 1,
                    type_id=type_id,
                    type_name=type_name,
                    sub_type=sub_type,
                )
                if cloud_type == 10006:
                    upsert_body_measurement(connection, key, row)
                if cloud_type == 1:
                    upsert_workout_segment(connection, key, row)
                total_rows += 1
            insert_deletions(
                connection,
                source=f"cloud:{cloud_type}",
                cloud_type=cloud_type,
                rows=response.get("deleteInfos") or [],
            )
            connection.commit()
            total_pages += 1
            if total_pages <= 3 or total_pages % 100 == 0:
                log(f"已入库 {total_pages} 个云端响应页，{total_rows} 条记录。")
    log(f"云端原始页入库结束：{total_pages} 页，{total_rows} 条记录。")


def ingest_daily_pages(connection: sqlite3.Connection, output: Path) -> None:
    total_pages = 0
    total_rows = 0
    daily_root = output / "raw" / "daily"
    for endpoint_dir in sorted(path for path in daily_root.glob("*") if path.is_dir()):
        endpoint = endpoint_dir.name
        for file in sorted(endpoint_dir.glob("*.json.gz")):
            page = read_gzip_json(file)
            response = page.get("response") or {}
            source_prefix = "time" if endpoint == "getSportsDataByTime" else "daily"
            source = f"{source_prefix}:{endpoint}"
            for kind, row in aggregate_container_rows(response):
                type_id, type_name, sub_type = resolve_record_type(None, row)
                key = upsert_data_record(
                    connection,
                    source=source,
                    row=row,
                    kind=kind,
                    cloud_type=None,
                    category=None,
                    type_id=type_id,
                    type_name=type_name,
                    sub_type=sub_type,
                )
                if endpoint == "getSportsStat" and kind == "sportStat":
                    upsert_daily_activity(connection, key, row)
                if endpoint in {"getHealthStat", "getSleepStat"}:
                    upsert_daily_health(connection, key, kind, row)
                total_rows += 1
            insert_deletions(
                connection,
                source=source,
                cloud_type=None,
                rows=response.get("deleteInfos") or [],
            )
            connection.commit()
            total_pages += 1
            if total_pages <= 3 or total_pages % 100 == 0:
                log(f"已入库 {total_pages} 个汇总响应页，{total_rows} 条记录。")
    log(f"汇总原始页入库结束：{total_pages} 页，{total_rows} 条记录。")


def build_workout_sessions(connection: sqlite3.Connection) -> None:
    rows = connection.execute(
        """
        SELECT record_key, sport_type, device_code, start_ms, end_ms, start_day,
               duration_min, steps, distance_m, calories_kcal
        FROM workout_segments
        WHERE start_ms IS NOT NULL AND end_ms IS NOT NULL AND end_ms >= start_ms
        ORDER BY sport_type, device_code, start_ms
        """
    ).fetchall()
    connection.execute("DELETE FROM workout_sessions")
    sessions: list[tuple[Any, ...]] = []
    current: dict[str, Any] | None = None
    gap_ms = 10 * 60 * 1000

    def emit() -> None:
        nonlocal current
        if not current:
            return
        start = int(current["start"])
        end = int(current["end"])
        duration = (end - start) / 60000
        session_key = hashlib.sha1(
            f"{current['sport_type']}|{current['device_code']}|{start}|{end}".encode("utf-8")
        ).hexdigest()
        payload = {
            "sportType": current["sport_type"],
            "deviceCode": current["device_code"],
            "startTime": start,
            "endTime": end,
            "segmentCount": current["segments"],
        }
        sessions.append(
            (
                session_key,
                current["sport_type"],
                current["device_code"],
                start,
                end,
                current["start_day"],
                duration,
                current["steps"],
                current["distance_m"],
                current["calories_kcal"],
                current["segments"],
                json_text(payload),
            )
        )
        current = None

    for record_key, sport_type, device_code, start_ms, end_ms, start_day, duration, steps, distance, calories in rows:
        item = {
            "sport_type": sport_type,
            "device_code": device_code,
            "start": start_ms,
            "end": end_ms,
            "start_day": start_day,
            "duration": duration or 0,
            "steps": steps or 0,
            "distance_m": distance or 0,
            "calories_kcal": calories or 0,
        }
        if (
            current
            and current["sport_type"] == item["sport_type"]
            and current["device_code"] == item["device_code"]
            and int(item["start"]) <= int(current["end"]) + gap_ms
        ):
            current["end"] = max(current["end"], item["end"])
            current["duration"] += item["duration"]
            current["steps"] += item["steps"]
            current["distance_m"] += item["distance_m"]
            current["calories_kcal"] += item["calories_kcal"]
            current["segments"] += 1
        else:
            emit()
            current = {
                **item,
                "segments": 1,
            }
    emit()
    connection.executemany(
        """
        INSERT OR REPLACE INTO workout_sessions(
            session_key, sport_type, device_code, start_ms, end_ms, start_day,
            duration_min, steps, distance_m, calories_kcal, segment_count, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        sessions,
    )
    connection.commit()
    log(f"运动片段已合并为 {len(sessions)} 个会话。")


def build_daily_features(connection: sqlite3.Connection) -> None:
    connection.execute("DELETE FROM daily_features")
    connection.execute(
        """
        INSERT INTO daily_features(day, updated_at)
        SELECT day, ?
        FROM (
            SELECT record_day AS day FROM daily_activity WHERE record_day IS NOT NULL
            UNION
            SELECT record_day AS day FROM time_series_points WHERE record_day IS NOT NULL
            UNION
            SELECT end_day AS day FROM sleep_sessions WHERE end_day IS NOT NULL
            UNION
            SELECT start_day AS day FROM workout_sessions WHERE start_day IS NOT NULL
            UNION
            SELECT record_day AS day FROM body_measurements WHERE record_day IS NOT NULL
            UNION
            SELECT record_day AS day FROM daily_health WHERE record_day IS NOT NULL
        )
        WHERE day IS NOT NULL
        """,
        (iso_now(),),
    )
    connection.execute(
        """
        UPDATE daily_features SET
            steps = (
                SELECT MAX(steps) FROM daily_activity
                WHERE daily_activity.record_day = daily_features.day
            ),
            distance_km = (
                SELECT MAX(distance_m) / 1000.0 FROM daily_activity
                WHERE daily_activity.record_day = daily_features.day
            ),
            active_calories_kcal = (
                SELECT MAX(calorie_kcal) FROM daily_activity
                WHERE daily_activity.record_day = daily_features.day
            ),
            floors = (
                SELECT MAX(floor) FROM daily_activity
                WHERE daily_activity.record_day = daily_features.day
            ),
            activity_minutes = (
                SELECT MAX(duration_min) FROM daily_activity
                WHERE daily_activity.record_day = daily_features.day
            ),
            active_hours = (
                SELECT MAX(active_hours) FROM daily_activity
                WHERE daily_activity.record_day = daily_features.day
            ),
            mid_high_intensity_min = (
                SELECT MAX(mid_high_intensity_min) FROM daily_activity
                WHERE daily_activity.record_day = daily_features.day
            ),
            hr_min = (
                SELECT MIN(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 7
                  AND time_series_points.value_num BETWEEN 20 AND 250
                  AND (time_series_points.key = 'DATA_POINT_DYNAMIC_HEARTRATE'
                       OR time_series_points.key_name = '动态心率')
            ),
            hr_max = (
                SELECT MAX(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 7
                  AND time_series_points.value_num BETWEEN 20 AND 250
                  AND (time_series_points.key = 'DATA_POINT_DYNAMIC_HEARTRATE'
                       OR time_series_points.key_name = '动态心率')
            ),
            hr_avg = (
                SELECT AVG(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 7
                  AND time_series_points.value_num BETWEEN 20 AND 250
                  AND (time_series_points.key = 'DATA_POINT_DYNAMIC_HEARTRATE'
                       OR time_series_points.key_name = '动态心率')
            ),
            hr_samples = (
                SELECT COUNT(*) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 7
                  AND time_series_points.value_num BETWEEN 20 AND 250
                  AND (time_series_points.key = 'DATA_POINT_DYNAMIC_HEARTRATE'
                       OR time_series_points.key_name = '动态心率')
            ),
            resting_hr = (
                SELECT AVG(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 7
                  AND time_series_points.value_num BETWEEN 20 AND 150
                  AND (time_series_points.key IN (
                        'DATA_POINT_REST_HEARTRATE',
                        'DATA_POINT_NEW_REST_HEARTRATE'
                      )
                      OR time_series_points.key_name LIKE '%静息%')
            ),
            stress_min = (
                SELECT MIN(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 11
                  AND time_series_points.value_num BETWEEN 0 AND 100
            ),
            stress_max = (
                SELECT MAX(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 11
                  AND time_series_points.value_num BETWEEN 0 AND 100
            ),
            stress_avg = (
                SELECT AVG(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 11
                  AND time_series_points.value_num BETWEEN 0 AND 100
            ),
            stress_samples = (
                SELECT COUNT(*) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 11
                  AND time_series_points.value_num BETWEEN 0 AND 100
            ),
            spo2_min = (
                SELECT MIN(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 16
                  AND time_series_points.value_num BETWEEN 50 AND 100
            ),
            spo2_max = (
                SELECT MAX(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 16
                  AND time_series_points.value_num BETWEEN 50 AND 100
            ),
            spo2_avg = (
                SELECT AVG(value_num) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 16
                  AND time_series_points.value_num BETWEEN 50 AND 100
            ),
            spo2_samples = (
                SELECT COUNT(*) FROM time_series_points
                WHERE time_series_points.record_day = daily_features.day
                  AND time_series_points.type_id = 16
                  AND time_series_points.value_num BETWEEN 50 AND 100
            ),
            sleep_minutes = (
                SELECT COALESCE(
                    (
                        SELECT SUM(sleep_minutes) FROM sleep_sessions
                        WHERE sleep_sessions.end_day = daily_features.day
                          AND sleep_sessions.type_id = 700013
                    ),
                    (
                        SELECT SUM(sleep_minutes) FROM sleep_sessions
                        WHERE sleep_sessions.end_day = daily_features.day
                          AND sleep_sessions.type_id = 9
                    )
                )
            ),
            sleep_score = (
                SELECT MAX(sleep_score) FROM sleep_sessions
                WHERE sleep_sessions.end_day = daily_features.day
                  AND sleep_sessions.type_id = 700013
            ),
            sleep_deep_minutes = (
                SELECT COALESCE(
                    (
                        SELECT SUM(deep_min) FROM sleep_sessions
                        WHERE sleep_sessions.end_day = daily_features.day
                          AND sleep_sessions.type_id = 700013
                    ),
                    (
                        SELECT SUM(deep_min) FROM sleep_sessions
                        WHERE sleep_sessions.end_day = daily_features.day
                          AND sleep_sessions.type_id = 9
                    )
                )
            ),
            sleep_efficiency_pct = (
                SELECT COALESCE(
                    (
                        SELECT AVG(efficiency_pct) FROM sleep_sessions
                        WHERE sleep_sessions.end_day = daily_features.day
                          AND sleep_sessions.type_id = 700013
                    ),
                    (
                        SELECT AVG(efficiency_pct) FROM sleep_sessions
                        WHERE sleep_sessions.end_day = daily_features.day
                          AND sleep_sessions.type_id = 9
                    )
                )
            ),
            weight_kg = (
                SELECT weight_kg FROM body_measurements
                WHERE body_measurements.record_day = daily_features.day
                  AND weight_kg IS NOT NULL
                ORDER BY start_ms DESC LIMIT 1
            ),
            body_fat_pct = (
                SELECT body_fat_pct FROM body_measurements
                WHERE body_measurements.record_day = daily_features.day
                  AND body_fat_pct IS NOT NULL
                ORDER BY start_ms DESC LIMIT 1
            ),
            bmi = (
                SELECT bmi FROM body_measurements
                WHERE body_measurements.record_day = daily_features.day
                  AND bmi IS NOT NULL
                ORDER BY start_ms DESC LIMIT 1
            ),
            height_cm = (
                SELECT height_cm FROM body_measurements
                WHERE body_measurements.record_day = daily_features.day
                  AND height_cm IS NOT NULL
                ORDER BY start_ms DESC LIMIT 1
            ),
            workout_count = (
                SELECT NULLIF(COUNT(*), 0) FROM workout_sessions
                WHERE workout_sessions.start_day = daily_features.day
            ),
            workout_minutes = (
                SELECT NULLIF(SUM(duration_min), 0) FROM workout_sessions
                WHERE workout_sessions.start_day = daily_features.day
            ),
            updated_at = ?
        """,
        (iso_now(),),
    )
    connection.commit()
    count = connection.execute("SELECT COUNT(*) FROM daily_features").fetchone()[0]
    log(f"日级特征表已重建：{count} 天。")


def export_daily_csv(connection: sqlite3.Connection, path: Path) -> None:
    cursor = connection.execute(
        """
        SELECT
            substr(printf('%08d', day), 1, 4) || '-' ||
            substr(printf('%08d', day), 5, 2) || '-' ||
            substr(printf('%08d', day), 7, 2) AS date,
            steps, distance_km, active_calories_kcal, floors, activity_minutes,
            active_hours, mid_high_intensity_min, hr_min, hr_max, hr_avg,
            hr_samples, resting_hr, stress_min, stress_max, stress_avg,
            stress_samples, spo2_min, spo2_max, spo2_avg, spo2_samples,
            sleep_minutes, sleep_score, sleep_deep_minutes, sleep_efficiency_pct,
            weight_kg, body_fat_pct, bmi, height_cm, workout_count, workout_minutes
        FROM daily_features
        ORDER BY day
        """
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow([item[0] for item in cursor.description])
            writer.writerows(cursor)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def table_count(connection: sqlite3.Connection, table: str) -> int:
    return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def build_warehouse(
    output: Path,
    plan: dict[int, dict[str, Any]],
    *,
    key_names: dict[str, str],
) -> dict[str, Any]:
    global KEY_NAMES
    KEY_NAMES = key_names
    db_path = output / "health.sqlite3"
    connection = connect_db(db_path)
    try:
        populate_type_lookup(connection, plan)
        connection.commit()
        log("开始把原始响应页写入 SQLite…")
        ingest_cloud_pages(connection, output, plan)
        ingest_daily_pages(connection, output)
        rebuild_sleep_sessions(connection)
        build_workout_sessions(connection)
        build_daily_features(connection)
        export_daily_csv(connection, output / "daily_features.csv")
        warehouse = {
            "generatedAt": iso_now(),
            "source": SOURCE_LABEL,
            "database": str(db_path),
            "credentialsIncluded": False,
            "counts": {
                "records": table_count(connection, "data_records"),
                "timeSeriesPoints": table_count(connection, "time_series_points"),
                "dailyActivity": table_count(connection, "daily_activity"),
                "dailyHealth": table_count(connection, "daily_health"),
                "bodyMeasurements": table_count(connection, "body_measurements"),
                "sleepSessions": table_count(connection, "sleep_sessions"),
                "workoutSegments": table_count(connection, "workout_segments"),
                "workoutSessions": table_count(connection, "workout_sessions"),
                "dailyFeatureDays": table_count(connection, "daily_features"),
            },
            "dailyFeaturesCsv": str(output / "daily_features.csv"),
        }
        connection.executemany(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
            [
                ("warehouse_built_at", warehouse["generatedAt"]),
                ("record_count", str(warehouse["counts"]["records"])),
                ("time_series_point_count", str(warehouse["counts"]["timeSeriesPoints"])),
            ],
        )
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        write_json_atomic(output / "warehouse-manifest.json", warehouse)
        log(
            "SQLite 健康库构建完成："
            f"{warehouse['counts']['records']} 条记录，"
            f"{warehouse['counts']['timeSeriesPoints']} 个采样点，"
            f"{warehouse['counts']['dailyFeatureDays']} 天特征。"
        )
        return warehouse
    finally:
        connection.close()


TERMINAL_GROUP_STATES = {"data", "empty", "unsupported", "no_target"}


def collect_inventory(
    output: Path,
    plan: dict[int, dict[str, Any]],
    targets: dict[int, int],
) -> dict[str, Any]:
    groups: list[dict[str, Any]] = []
    for cloud_type in sorted(plan):
        state = load_checkpoint(checkpoint_path(output, cloud_type))
        group = plan[cloud_type]
        groups.append(
            {
                "cloudType": cloud_type,
                "category": int(group["category"]),
                "types": [
                    {
                        "typeId": item["typeId"],
                        "name": item["name"],
                        "subTypes": item["subTypes"],
                    }
                    for item in group["types"]
                ],
                "target": state.get("target", targets.get(cloud_type)),
                "status": state.get("status", "not_started"),
                "complete": bool(state.get("complete")),
                "pages": int(state.get("pages") or 0),
                "records": int(state.get("records") or 0),
                "deletions": int(state.get("deletions") or 0),
                "firstDate": state.get("firstDate"),
                "lastDate": state.get("lastDate"),
                "reason": state.get("reason"),
                "lastError": state.get("lastError"),
            }
        )
    activity = load_checkpoint(checkpoint_path(output, 1))
    if activity:
        groups.append(
            {
                "cloudType": 1,
                "category": 1,
                "types": [{"typeId": 1, "name": "ACTIVITY_SEGMENTS", "subTypes": []}],
                "target": activity.get("target", targets.get(1)),
                "status": activity.get("status", "not_started"),
                "complete": bool(activity.get("complete")),
                "pages": int(activity.get("pages") or 0),
                "records": int(activity.get("records") or 0),
                "deletions": int(activity.get("deletions") or 0),
                "firstDate": activity.get("firstDate"),
                "lastDate": activity.get("lastDate"),
                "reason": activity.get("reason"),
                "lastError": activity.get("lastError"),
            }
        )
    daily: list[dict[str, Any]] = []
    for state_file in sorted((output / "checkpoints").glob("daily-*.json")):
        state = load_checkpoint(state_file)
        daily.append(
            {
                "endpoint": state.get("endpoint") or state_file.stem.removeprefix("daily-"),
                "path": state.get("path"),
                "status": state.get("status", "not_started"),
                "complete": bool(state.get("complete")),
                "pages": int(state.get("pages") or 0),
                "records": int(state.get("records") or 0),
                "firstDate": state.get("firstDate"),
                "lastDate": state.get("lastDate"),
            }
        )
    groups_complete = all(item["status"] in TERMINAL_GROUP_STATES for item in groups)
    daily_complete = all(item["complete"] for item in daily)
    dates = [
        value
        for item in groups + daily
        for value in (item.get("firstDate"), item.get("lastDate"))
        if value
    ]
    inventory = {
        "generatedAt": iso_now(),
        "source": SOURCE_LABEL,
        "status": "complete" if groups_complete and daily_complete else "partial",
        "credentialsIncluded": False,
        "summary": {
            "cloudGroups": len(groups),
            "records": sum(item["records"] for item in groups),
            "pages": sum(item["pages"] for item in groups),
            "firstDate": min(dates) if dates else None,
            "lastDate": max(dates) if dates else None,
            "dailyEndpoints": len(daily),
        },
        "cloudGroups": groups,
        "dailyEndpoints": daily,
        "excluded": {
            "types": [
                {"typeId": type_id, "reason": reason}
                for type_id, reason in sorted(EXCLUDED_TYPE_REASONS.items())
            ],
            "clouds": [
                {"cloudType": cloud_type, "reason": reason}
                for cloud_type, reason in sorted(EXCLUDED_CLOUDS.items())
            ],
        },
    }
    write_json_atomic(output / "inventory.json", inventory)
    csv_path = output / "inventory.csv"
    temporary = csv_path.with_name(f".{csv_path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                [
                    "cloud_type",
                    "category",
                    "types",
                    "status",
                    "complete",
                    "pages",
                    "records",
                    "first_date",
                    "last_date",
                    "reason",
                ]
            )
            for item in groups:
                writer.writerow(
                    [
                        item["cloudType"],
                        item["category"],
                        ",".join(str(value["typeId"]) for value in item["types"]),
                        item["status"],
                        item["complete"],
                        item["pages"],
                        item["records"],
                        item["firstDate"],
                        item["lastDate"],
                        item["reason"] or "",
                    ]
                )
        os.replace(temporary, csv_path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return inventory


def detected_start_date(output: Path) -> dt.date:
    values: list[dt.date] = []
    for file in sorted((output / "checkpoints").glob("cloud-*.json")):
        state = load_checkpoint(file)
        if state.get("firstDate"):
            try:
                values.append(dt.date.fromisoformat(state["firstDate"]))
            except ValueError:
                pass
    for file in sorted((output / "checkpoints").glob("daily-*.json")):
        state = load_checkpoint(file)
        if state.get("firstDate"):
            try:
                values.append(dt.date.fromisoformat(state["firstDate"]))
            except ValueError:
                pass
    return min(values) if values else dt.date(2021, 1, 1)


def ordered_groups(plan: dict[int, dict[str, Any]]) -> list[int]:
    priority = [7, 9, 11, 16, 10006, 700013, 30001, 34001, 500005, 500002, 500044, 1]
    result = [value for value in priority if value in plan or value == 1]
    result.extend(sorted(value for value in plan if value not in result))
    return result


def run_scan(args: argparse.Namespace, *, inventory_only: bool) -> int:
    definitions = load_type_definitions()
    plan = build_cloud_plan(definitions)
    key_names = build_key_names(definitions)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    client = load_client(args.session.resolve())
    targets = get_targets(client, sorted(plan))
    write_json_atomic(output / "sync-targets.json", targets)
    budget = RequestBudget(args.max_requests)
    interrupted: str | None = None
    try:
        for cloud_type in ordered_groups(plan):
            if cloud_type == 1:
                scan_activity_segments(
                    client,
                    output,
                    targets.get(1),
                    budget,
                    max_pages=1 if inventory_only else args.max_pages_per_type,
                )
            else:
                group = plan[cloud_type]
                scan_cloud_group(
                    client,
                    output,
                    group,
                    targets.get(cloud_type),
                    budget,
                    max_pages=1 if inventory_only else args.max_pages_per_type,
                )
            collect_inventory(output, plan, targets)
    except PauseBackfill as error:
        interrupted = str(error)
        log(f"扫描已暂停：{interrupted}")
    except StopBackfill as error:
        interrupted = str(error)
        log(f"扫描因认证或限流停止：{interrupted}")

    inventory = collect_inventory(output, plan, targets)
    if inventory_only:
        print(
            json_text(
                {
                    "status": inventory["status"],
                    "summary": inventory["summary"],
                    "inventory": str(output / "inventory.json"),
                    "interrupted": interrupted,
                }
            )
        )
        return 2 if interrupted or inventory["status"] != "complete" else 0

    start_date = args.since or detected_start_date(output)
    end_date = args.until or dt.datetime.now(ZONE).date()
    if start_date > end_date:
        raise BackfillError("起始日期晚于结束日期")
    log(f"历史汇总补扫范围：{start_date.isoformat()} 至 {end_date.isoformat()}。")
    for name, spec in DAILY_ENDPOINTS.items():
        if interrupted:
            break
        try:
            scan_date_endpoint(
                client,
                output,
                name,
                spec,
                start_date,
                end_date,
                budget,
                split_on_unsupported=name != "getSportsDataByTime",
            )
        except PauseBackfill as error:
            interrupted = str(error)
            log(f"扫描已暂停：{interrupted}")
        except StopBackfill as error:
            interrupted = str(error)
            log(f"扫描因认证或限流停止：{interrupted}")
        collect_inventory(output, plan, targets)

    inventory = collect_inventory(output, plan, targets)
    warehouse = None
    if not args.no_db:
        warehouse = build_warehouse(output, plan, key_names=key_names)
    summary = {
        "status": inventory["status"],
        "summary": inventory["summary"],
        "inventory": str(output / "inventory.json"),
        "database": warehouse["database"] if warehouse else None,
        "warehouse": warehouse,
        "interrupted": interrupted,
    }
    print(json_text(summary))
    return 0 if inventory["status"] == "complete" and not interrupted else 2


def run_status(args: argparse.Namespace) -> int:
    output = args.output.resolve()
    inventory_path = output / "inventory.json"
    warehouse_path = output / "warehouse-manifest.json"
    result: dict[str, Any] = {
        "output": str(output),
        "inventory": None,
        "warehouse": None,
    }
    if inventory_path.is_file():
        inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
        result["inventory"] = {
            "status": inventory.get("status"),
            "summary": inventory.get("summary"),
            "generatedAt": inventory.get("generatedAt"),
        }
    if warehouse_path.is_file():
        result["warehouse"] = json.loads(warehouse_path.read_text(encoding="utf-8"))
    print(json_text(result))
    return 0


def run_build_db(args: argparse.Namespace) -> int:
    definitions = load_type_definitions()
    plan = build_cloud_plan(definitions)
    key_names = build_key_names(definitions)
    output = args.output.resolve()
    warehouse = build_warehouse(output, plan, key_names=key_names)
    print(json_text(warehouse))
    return 0


def parse_date(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("日期格式应为 YYYY-MM-DD") from error


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["inventory", "backfill", "status", "build-db"])
    parser.add_argument("--session", type=Path, default=DEFAULT_SESSION)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--since", type=parse_date, default=None)
    parser.add_argument("--until", type=parse_date, default=None)
    parser.add_argument(
        "--max-pages-per-type",
        type=int,
        default=0,
        help="0 表示每个云端类型不限页数；用于分批回填时限制本次工作量。",
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=0,
        help="0 表示不限制本次网络请求数。",
    )
    parser.add_argument("--no-db", action="store_true", help="只抓取原始数据，不构建 SQLite。")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.max_pages_per_type < 0 or args.max_requests < 0:
        parser.error("--max-pages-per-type 和 --max-requests 不能为负数")
    try:
        if args.command == "status":
            return run_status(args)
        if args.command == "build-db":
            return run_build_db(args)
        return run_scan(args, inventory_only=args.command == "inventory")
    except (BackfillError, h.HealthError, OSError, ValueError, KeyError, sqlite3.Error) as error:
        message = str(error) if isinstance(error, BackfillError) else "本地导出或入库失败，敏感细节已省略"
        print(json_text({"error": message}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())


