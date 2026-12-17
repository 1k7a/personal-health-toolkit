#!/usr/bin/env python3
"""Generate a local personal-health baseline from the Huawei warehouse."""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import sqlite3
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATABASE = ROOT / "exports" / "huawei-history" / "health.sqlite3"
DEFAULT_OUTPUT = ROOT / "exports" / "huawei-history" / "analysis"
CST = timezone(timedelta(hours=8))
PRIMARY_FIELDS = (
    "steps",
    "active_calories_kcal",
    "hr_avg",
    "resting_hr",
    "stress_avg",
    "spo2_avg",
    "spo2_min",
    "sleep_main_minutes",
    "sleep_score",
    "movement_bout_minutes",
)

FIELD_LABELS = {
    "steps": ("步数", "步"),
    "active_calories_kcal": ("活动热量", "kcal"),
    "hr_avg": ("全天采样平均心率", "bpm"),
    "resting_hr": ("静息心率", "bpm"),
    "stress_avg": ("日均压力", "分"),
    "spo2_avg": ("日均血氧", "%"),
    "spo2_min": ("日最低血氧", "%"),
    "sleep_main_minutes": ("夜间主睡眠", "分钟"),
    "sleep_score": ("睡眠得分", "分"),
    "movement_bout_minutes": ("活动回合时长", "分钟"),
}

SPECIAL_TYPES = {
    500002: "睡眠呼吸暂停标记",
    500007: "心律失常 PPG 结果",
    700004: "心律失常 PPG 原始记录",
    400011: "体温",
    400012: "皮肤温度",
    700009: "心电图记录",
    700017: "手表健康检查快照",
    400014: "高温报警",
    600002: "饮食记录",
}


def parse_day(value: int | str) -> date:
    text = str(value)
    return date(int(text[:4]), int(text[4:6]), int(text[6:8]))


def date_number(value: date) -> int:
    return value.year * 10000 + value.month * 100 + value.day


def clock_from_epoch(ms: int) -> float:
    value = datetime.fromtimestamp(ms / 1000, CST)
    hour = value.hour + value.minute / 60 + value.second / 3600
    return hour + 24 if hour < 12 else hour


def wake_clock_from_epoch(ms: int) -> float:
    value = datetime.fromtimestamp(ms / 1000, CST)
    return value.hour + value.minute / 60 + value.second / 3600


def clock_text(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return ""
    normalized = value % 24
    hour = int(normalized)
    minute = int(round((normalized - hour) * 60))
    if minute == 60:
        hour = (hour + 1) % 24
        minute = 0
    return f"{hour:02d}:{minute:02d}"


def duration_text(minutes: float | None) -> str:
    if minutes is None or not math.isfinite(minutes):
        return "—"
    hours = int(minutes // 60)
    remainder = int(round(minutes - hours * 60))
    if remainder == 60:
        hours += 1
        remainder = 0
    return f"{hours}小时{remainder:02d}分"


def finite_value(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def quantile(values: Iterable[float], probability: float) -> float | None:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def summarize(values: Iterable[Any]) -> dict[str, float | int | None]:
    clean = [number for value in values if (number := finite_value(value)) is not None]
    if not clean:
        return {
            "n": 0,
            "mean": None,
            "sd": None,
            "median": None,
            "p05": None,
            "p25": None,
            "p75": None,
            "p95": None,
            "min": None,
            "max": None,
        }
    return {
        "n": len(clean),
        "mean": statistics.fmean(clean),
        "sd": statistics.stdev(clean) if len(clean) > 1 else 0.0,
        "median": quantile(clean, 0.5),
        "p05": quantile(clean, 0.05),
        "p25": quantile(clean, 0.25),
        "p75": quantile(clean, 0.75),
        "p95": quantile(clean, 0.95),
        "min": min(clean),
        "max": max(clean),
    }


def connect_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def load_daily(connection: sqlite3.Connection, cutoff: date) -> list[dict[str, Any]]:
    cutoff_number = date_number(cutoff)
    cursor = connection.execute(
        "SELECT * FROM daily_features WHERE day <= ? ORDER BY day",
        (cutoff_number,),
    )
    rows: list[dict[str, Any]] = []
    for record in cursor:
        row = dict(record)
        row["date"] = parse_day(row["day"])
        row["date_text"] = row["date"].isoformat()
        rows.append(row)
    return rows


def select_sleep_main(sessions: list[dict[str, Any]]) -> dict[str, Any] | None:
    candidates = [
        row
        for row in sessions
        if row.get("type_id") == 700013
        and 120 <= (finite_value(row.get("duration_min")) or 0) <= 960
    ]
    if not candidates:
        candidates = [
            row
            for row in sessions
            if row.get("type_id") == 9
            and 120 <= (finite_value(row.get("duration_min")) or 0) <= 960
        ]
    return max(candidates, key=lambda row: finite_value(row.get("duration_min")) or 0) if candidates else None


def load_sleep(connection: sqlite3.Connection, cutoff: date) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    rows = [
        dict(record)
        for record in connection.execute(
            """
            SELECT type_id, end_day, start_ms, end_ms, duration_min, sleep_score,
                   efficiency_pct, deep_min, light_min, rem_min, wake_min, latency_min
            FROM sleep_sessions
            WHERE end_day <= ?
            """,
            (date_number(cutoff),),
        )
    ]
    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("end_day") is not None:
            grouped[int(row["end_day"])].append(row)

    result: dict[int, dict[str, Any]] = {}
    quality = Counter()
    quality["sessions"] = len(rows)
    quality["days"] = len(grouped)
    quality["all_nights"] = 0
    quality["excluded_long_sessions"] = 0
    quality["excluded_long_days"] = 0
    quality["days_without_main"] = 0
    quality["efficiency_over_100"] = 0
    quality["latency_sentinel"] = 0

    for day, sessions in grouped.items():
        valid_sessions = []
        for row in sessions:
            duration = finite_value(row.get("duration_min"))
            if duration is None:
                continue
            if duration > 960:
                quality["excluded_long_sessions"] += 1
                continue
            valid_sessions.append(row)
        if any((finite_value(row.get("duration_min")) or 0) > 960 for row in sessions):
            quality["excluded_long_days"] += 1

        main = select_sleep_main(valid_sessions)
        details = valid_sessions if valid_sessions else sessions
        nap_sessions = [
            row
            for row in details
            if row is not main
            and row.get("type_id") == 700013
            and 7 <= (finite_value(row.get("duration_min")) or 0) < 180
        ]
        main_duration = finite_value(main.get("duration_min")) if main else None
        nap_minutes = sum(finite_value(row.get("duration_min")) or 0 for row in nap_sessions)
        total_with_naps = (main_duration or 0) + nap_minutes
        if not main:
            quality["days_without_main"] += 1

        night: dict[str, Any] = {
            "sleep_main_minutes": None,
            "sleep_main_start": None,
            "sleep_main_end": None,
            "sleep_bed_clock": None,
            "sleep_wake_clock": None,
            "sleep_mid_clock": None,
            "sleep_score": None,
            "sleep_efficiency_pct": None,
            "sleep_main_deep_minutes": None,
            "sleep_main_deep_pct": None,
            "sleep_nap_count": len(nap_sessions),
            "sleep_nap_minutes": nap_minutes or None,
            "sleep_total_with_naps": total_with_naps or None,
            "sleep_main_source_type": None,
            "stage_deep_pct": None,
            "stage_light_pct": None,
            "stage_rem_pct": None,
            "stage_wake_pct": None,
            "stage_deep_minutes": None,
            "stage_rem_minutes": None,
            "stage_wake_minutes": None,
        }
        if main:
            quality["all_nights"] += 1
            duration = finite_value(main.get("duration_min")) or 0
            start_ms = int(main.get("start_ms") or 0)
            end_ms = int(main.get("end_ms") or 0)
            bed = clock_from_epoch(start_ms) if start_ms else None
            wake = wake_clock_from_epoch(end_ms) if end_ms else None
            night.update(
                {
                    "sleep_main_minutes": duration,
                    "sleep_main_start": start_ms,
                    "sleep_main_end": end_ms,
                    "sleep_bed_clock": bed,
                    "sleep_wake_clock": wake,
                    "sleep_mid_clock": ((bed + duration / 120) % 24) if bed is not None else None,
                    "sleep_main_source_type": main.get("type_id"),
                }
            )
            score = finite_value(main.get("sleep_score"))
            if score is not None and 1 <= score <= 100:
                night["sleep_score"] = score
            efficiency = finite_value(main.get("efficiency_pct"))
            if efficiency is not None and 0 < efficiency <= 100:
                night["sleep_efficiency_pct"] = efficiency
            deep = finite_value(main.get("deep_min"))
            if deep is not None and 0 <= deep <= duration:
                night["sleep_main_deep_minutes"] = deep
                night["sleep_main_deep_pct"] = deep / duration * 100 if duration else None

        stage_sessions = [
            row
            for row in details
            if row.get("type_id") == 9
            and 120 <= (finite_value(row.get("duration_min")) or 0) <= 960
        ]
        if stage_sessions:
            stage = max(stage_sessions, key=lambda row: finite_value(row.get("duration_min")) or 0)
            deep = finite_value(stage.get("deep_min")) or 0
            light = finite_value(stage.get("light_min")) or 0
            rem = finite_value(stage.get("rem_min")) or 0
            wake_minutes = finite_value(stage.get("wake_min")) or 0
            total = deep + light + rem + wake_minutes
            if total > 0:
                night.update(
                    {
                        "stage_deep_pct": deep / total * 100,
                        "stage_light_pct": light / total * 100,
                        "stage_rem_pct": rem / total * 100,
                        "stage_wake_pct": wake_minutes / total * 100,
                        "stage_deep_minutes": deep,
                        "stage_rem_minutes": rem,
                        "stage_wake_minutes": wake_minutes,
                    }
                )
        result[day] = night

    for row in rows:
        efficiency = finite_value(row.get("efficiency_pct"))
        if efficiency is not None and efficiency > 100:
            quality["efficiency_over_100"] += 1
        latency = finite_value(row.get("latency_min"))
        if latency is not None and latency > 1000:
            quality["latency_sentinel"] += 1
    return result, dict(quality)


def merge_interval_minutes(intervals: list[tuple[int, int]]) -> float:
    clean = sorted((start, end) for start, end in intervals if start and end and end > start)
    if not clean:
        return 0.0
    merged: list[list[int]] = []
    for start, end in clean:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return sum(end - start for start, end in merged) / 60000


def load_movement(connection: sqlite3.Connection, cutoff: date) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    rows = [
        dict(record)
        for record in connection.execute(
            """
            SELECT sport_type, start_ms, end_ms, start_day, duration_min
            FROM workout_sessions
            WHERE start_day <= ?
            """,
            (date_number(cutoff),),
        )
    ]
    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("start_day") is not None and (finite_value(row.get("duration_min")) or 0) >= 5:
            grouped[int(row["start_day"])].append(row)
    result: dict[int, dict[str, Any]] = {}
    for day, sessions in grouped.items():
        result[day] = {
            "movement_bout_sessions": len(sessions),
            "movement_bout_minutes": merge_interval_minutes(
                [(int(row.get("start_ms") or 0), int(row.get("end_ms") or 0)) for row in sessions]
            ),
            "movement_bout_recorded_minutes": sum(
                finite_value(row.get("duration_min")) or 0 for row in sessions
            ),
        }
    type_counts = Counter(int(row["sport_type"]) for row in rows if row.get("sport_type") is not None)
    duration_bands = Counter()
    for row in rows:
        duration = finite_value(row.get("duration_min")) or 0
        if duration < 5:
            duration_bands["under_5"] += 1
        elif duration < 10:
            duration_bands["5_to_9"] += 1
        elif duration < 30:
            duration_bands["10_to_29"] += 1
        elif duration < 60:
            duration_bands["30_to_59"] += 1
        elif duration < 120:
            duration_bands["60_to_119"] += 1
        else:
            duration_bands["120_plus"] += 1
    quality = {
        "sessions": len(rows),
        "meaningful_sessions": sum(1 for row in rows if (finite_value(row.get("duration_min")) or 0) >= 5),
        "days_with_meaningful_sessions": len(grouped),
        "sport_type_counts": dict(type_counts),
        "duration_bands": dict(duration_bands),
    }
    return result, quality


def load_body(connection: sqlite3.Connection, cutoff: date) -> dict[str, Any]:
    rows = [
        dict(record)
        for record in connection.execute(
            """
            SELECT record_day, start_ms, weight_kg, body_fat_pct, bmi, height_cm,
                   muscle_mass_kg, basal_metabolism, visceral_fat_level, body_age,
                   body_score, payload_json
            FROM body_measurements
            WHERE record_day <= ?
            ORDER BY start_ms
            """,
            (date_number(cutoff),),
        )
    ]
    years: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        years[int(str(row["record_day"])[:4])].append(row)
    recent_start = int((cutoff - timedelta(days=365)).strftime("%Y%m%d"))
    recent = [row for row in rows if int(row["record_day"]) >= recent_start]
    if not recent and rows:
        recent = rows[-10:]
    profile: dict[str, Any] = {}
    for row in reversed(rows):
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except json.JSONDecodeError:
            continue
        points = payload.get("samplePoints") or []
        if not points:
            continue
        value = points[0].get("value")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                continue
        if not isinstance(value, dict):
            continue
        if profile:
            break
        profile = {
            key: value.get(key)
            for key in ("gender", "age", "height", "bodyWeight", "bmi", "bodyFatRate")
            if value.get(key) is not None
        }
        profile["record_day"] = int(row["record_day"])
    weights = [row for row in rows if finite_value(row.get("weight_kg")) is not None]
    return {
        "records": len(rows),
        "days": len({row["record_day"] for row in rows}),
        "first_day": min((row["record_day"] for row in rows), default=None),
        "last_day": max((row["record_day"] for row in rows), default=None),
        "weight_values": len(weights),
        "implausible_weight_count": sum(
            1 for row in weights if (finite_value(row["weight_kg"]) or 0) < 30
        ),
        "recent": recent,
        "profile": profile,
        "years": {
            year: {
                "records": len(items),
                "weights": summarize(row.get("weight_kg") for row in items),
                "body_fat": summarize(row.get("body_fat_pct") for row in items),
            }
            for year, items in sorted(years.items())
        },
    }


def load_special(connection: sqlite3.Connection, cutoff: date) -> dict[str, Any]:
    cutoff_number = date_number(cutoff)
    placeholders = ",".join("?" for _ in SPECIAL_TYPES)
    by_year: dict[int, dict[int, int]] = defaultdict(dict)
    totals: Counter[int] = Counter()
    for row in connection.execute(
        f"""
        SELECT type_id, substr(CAST(record_day AS TEXT), 1, 4) AS year, COUNT(*) AS n
        FROM data_records
        WHERE record_day <= ? AND type_id IN ({placeholders})
        GROUP BY type_id, year
        """,
        (cutoff_number, *SPECIAL_TYPES),
    ):
        type_id = int(row["type_id"])
        year = int(row["year"])
        by_year[type_id][year] = int(row["n"])
        totals[type_id] += int(row["n"])
    arrhythmia_levels: Counter[str] = Counter()
    for row in connection.execute(
        "SELECT value_json FROM time_series_points WHERE type_id = 500007 AND record_day <= ?",
        (cutoff_number,),
    ):
        try:
            value = json.loads(row["value_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(value, dict) and value.get("ppgIrregularHeartbeat") is not None:
            arrhythmia_levels[str(value["ppgIrregularHeartbeat"])] += 1
    apnea_levels: Counter[str] = Counter()
    for row in connection.execute(
        "SELECT value_json FROM time_series_points WHERE type_id = 500002 AND record_day <= ?",
        (cutoff_number,),
    ):
        try:
            value = json.loads(row["value_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(value, dict) and value.get("osaLevel") is not None:
            apnea_levels[str(value["osaLevel"])] += 1
    temperature: dict[str, dict[str, Any]] = {}
    for row in connection.execute(
        """
        SELECT type_id, COUNT(*), MIN(value_num), AVG(value_num), MAX(value_num)
        FROM time_series_points
        WHERE record_day <= ? AND type_id IN (400011, 400012)
        GROUP BY type_id
        """,
        (cutoff_number,),
    ):
        temperature[str(row[0])] = {
            "n": int(row[1]),
            "min": row[2],
            "mean": row[3],
            "max": row[4],
        }
    return {
        "totals": {SPECIAL_TYPES[key]: totals[key] for key in SPECIAL_TYPES},
        "by_year": {
            SPECIAL_TYPES[key]: {str(year): count for year, count in sorted(years.items())}
            for key, years in by_year.items()
        },
        "arrhythmia_raw_levels": dict(arrhythmia_levels),
        "apnea_raw_levels": dict(apnea_levels),
        "temperature": temperature,
    }


def merge_panel(
    daily: list[dict[str, Any]],
    sleep: dict[int, dict[str, Any]],
    movement: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    by_day = {int(row["day"]): row for row in daily}
    for day in set(sleep) | set(movement):
        if day not in by_day:
            parsed = parse_day(day)
            by_day[day] = {"day": day, "date": parsed, "date_text": parsed.isoformat()}
    for day, values in sleep.items():
        by_day[day].update(values)
    for day, values in movement.items():
        by_day[day].update(values)
    return [by_day[day] for day in sorted(by_day)]


def rows_between(rows: list[dict[str, Any]], start: date, end: date) -> list[dict[str, Any]]:
    return [row for row in rows if start <= row["date"] <= end]


def window_statement(rows: list[dict[str, Any]], field: str, start: date, end: date) -> dict[str, Any]:
    selected = rows_between(rows, start, end)
    stats = summarize(row.get(field) for row in selected)
    observed = [row["date"] for row in selected if finite_value(row.get(field)) is not None]
    return {
        **stats,
        "first": observed[0].isoformat() if observed else None,
        "last": observed[-1].isoformat() if observed else None,
    }


def build_coverage(rows: list[dict[str, Any]], cutoff: date) -> list[dict[str, Any]]:
    definitions = [
        ("steps", "步数日汇总"),
        ("active_calories_kcal", "活动热量"),
        ("hr_avg", "动态心率日汇总"),
        ("resting_hr", "静息心率"),
        ("stress_avg", "压力日均值"),
        ("spo2_avg", "血氧日均值"),
        ("sleep_main_minutes", "夜间主睡眠"),
        ("sleep_score", "睡眠得分"),
        ("movement_bout_minutes", "活动回合"),
        ("weight_kg", "体重"),
    ]
    output = []
    for field, label in definitions:
        observed = [
            row["date"]
            for row in rows
            if finite_value(row.get(field)) is not None
        ]

        def gap_details(values: list[date]) -> tuple[int, str, str]:
            gap_days = 0
            gap_start = None
            gap_end = None
            for previous, current in zip(values, values[1:]):
                gap = (current - previous).days - 1
                if gap > gap_days:
                    gap_days = gap
                    gap_start = previous + timedelta(days=1)
                    gap_end = current - timedelta(days=1)
            return (
                gap_days,
                gap_start.isoformat() if gap_start else "",
                gap_end.isoformat() if gap_end else "",
            )

        all_gap_days, all_gap_start, all_gap_end = gap_details(observed)
        output.append(
            {
                "field": field,
                "label": label,
                "n": len(observed),
                "first": observed[0].isoformat() if observed else "",
                "last": observed[-1].isoformat() if observed else "",
                "last_7": sum(1 for value in observed if (cutoff - value).days < 7),
                "last_28": sum(1 for value in observed if (cutoff - value).days < 28),
                "last_90": sum(1 for value in observed if (cutoff - value).days < 90),
                "last_365": sum(1 for value in observed if (cutoff - value).days < 365),
                "longest_gap_days": all_gap_days,
                "longest_gap_start": all_gap_start,
                "longest_gap_end": all_gap_end,
            }
        )
    return output


PERIOD_FIELDS = (
    "steps",
    "active_calories_kcal",
    "mid_high_intensity_min",
    "hr_avg",
    "resting_hr",
    "stress_avg",
    "spo2_avg",
    "spo2_min",
    "sleep_main_minutes",
    "sleep_score",
    "movement_bout_minutes",
)


def period_key(value: date, period: str) -> str:
    if period == "week":
        monday = value - timedelta(days=value.weekday())
        return monday.isoformat()
    if period == "month":
        return f"{value.year:04d}-{value.month:02d}"
    return f"{value.year:04d}"


def build_period_rows(rows: list[dict[str, Any]], period: str) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[period_key(row["date"], period)].append(row)
    output = []
    for key, items in sorted(grouped.items()):
        record: dict[str, Any] = {
            "period": key,
            "days_with_any_record": len(items),
            "first_day": items[0]["date"].isoformat(),
            "last_day": items[-1]["date"].isoformat(),
        }
        for field in PERIOD_FIELDS:
            stats = summarize(item.get(field) for item in items)
            record[f"{field}_n"] = stats["n"]
            record[f"{field}_mean"] = stats["mean"]
        spo2 = summarize(item.get("spo2_min") for item in items)
        record["spo2_min_lowest"] = spo2["min"]
        weights = [
            finite_value(item.get("weight_kg"))
            for item in items
            if finite_value(item.get("weight_kg")) is not None
        ]
        record["weight_kg_last"] = weights[-1] if weights else None
        efficiencies = [
            finite_value(item.get("sleep_efficiency_pct"))
            for item in items
            if finite_value(item.get("sleep_efficiency_pct")) is not None
        ]
        record["sleep_efficiency_n"] = len(efficiencies)
        record["sleep_efficiency_mean"] = (
            statistics.fmean(efficiencies) if efficiencies else None
        )
        output.append(record)
    return output


def build_metric_summary(rows: list[dict[str, Any]], cutoff: date) -> list[dict[str, Any]]:
    output = []
    for field in PRIMARY_FIELDS:
        label, unit = FIELD_LABELS[field]
        values = [row for row in rows if finite_value(row.get(field)) is not None]
        stats = summarize(row.get(field) for row in values)
        output.append(
            {
                "field": field,
                "label": label,
                "unit": unit,
                "n": stats["n"],
                "mean": stats["mean"],
                "sd": stats["sd"],
                "median": stats["median"],
                "p05": stats["p05"],
                "p25": stats["p25"],
                "p75": stats["p75"],
                "p95": stats["p95"],
                "min": stats["min"],
                "max": stats["max"],
                "first": values[0]["date"].isoformat() if values else "",
                "last": values[-1]["date"].isoformat() if values else "",
                "last_28_n": sum(1 for row in values if (cutoff - row["date"]).days < 28),
                "last_90_n": sum(1 for row in values if (cutoff - row["date"]).days < 90),
                "last_365_n": sum(1 for row in values if (cutoff - row["date"]).days < 365),
            }
        )
    return output


def build_weekday(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
    output = []
    for weekday, name in enumerate(names):
        items = [row for row in rows if row["date"].weekday() == weekday]
        steps = summarize(row.get("steps") for row in items)
        calories = summarize(row.get("active_calories_kcal") for row in items)
        output.append(
            {
                "weekday": name,
                "days": len(items),
                "steps_n": steps["n"],
                "steps_mean": steps["mean"],
                "steps_median": steps["median"],
                "active_calories_mean": calories["mean"],
            }
        )
    return output


def build_monitor(rows: list[dict[str, Any]], cutoff: date, body: dict[str, Any]) -> list[dict[str, Any]]:
    def window(field: str, days: int) -> dict[str, Any]:
        start = cutoff - timedelta(days=days - 1)
        return window_statement(rows, field, start, cutoff)

    output = []
    for field, domain, high_is_bad, low_is_bad in (
        ("steps", "活动", False, True),
        ("active_calories_kcal", "活动", False, True),
    ):
        recent = window(field, 7)
        baseline = window(field, 90)
        status = "样本不足"
        note = f"7天 {recent['n']} 个观测，90天 {baseline['n']} 个观测"
        if recent["n"] and baseline["n"] and baseline["mean"]:
            ratio = recent["mean"] / baseline["mean"]
            if recent["n"] >= 5 and baseline["n"] >= 20:
                if ratio < 0.7:
                    status = "偏低"
                elif ratio > 1.5:
                    status = "偏高"
                else:
                    status = "稳定"
                note = f"7日均值 / 90日均值 = {ratio * 100:.0f}%"
        output.append(
            {
                "domain": domain,
                "metric": FIELD_LABELS[field][0],
                "unit": FIELD_LABELS[field][1],
                "n_7d": recent["n"],
                "mean_7d": recent["mean"],
                "n_90d": baseline["n"],
                "mean_90d": baseline["mean"],
                "status": status,
                "note": note,
            }
        )

    recent = window("resting_hr", 7)
    baseline = window("resting_hr", 90)
    status = "样本不足"
    note = f"7天 {recent['n']} 个观测，90天 {baseline['n']} 个观测"
    if recent["n"] >= 4 and baseline["n"] >= 10 and recent["mean"] is not None and baseline["mean"] is not None:
        delta = recent["mean"] - baseline["mean"]
        if delta >= 5:
            status = "偏高"
        elif delta <= -5:
            status = "偏低"
        else:
            status = "稳定"
        note = f"较90日均值 {delta:+.1f} bpm"
    output.append(
        {
            "domain": "心血管",
            "metric": "静息心率",
            "unit": "bpm",
            "n_7d": recent["n"],
            "mean_7d": recent["mean"],
            "n_90d": baseline["n"],
            "mean_90d": baseline["mean"],
            "status": status,
            "note": note,
        }
    )

    recent = window("sleep_main_minutes", 7)
    baseline = window("sleep_main_minutes", 90)
    status = "样本不足"
    note = f"7天 {recent['n']} 个主睡眠夜，90天 {baseline['n']} 个主睡眠夜"
    if recent["n"] >= 4 and recent["mean"] is not None:
        hours = recent["mean"] / 60
        if recent["mean"] < 360:
            status = "明显偏短"
        elif recent["mean"] < 420:
            status = "低于7小时"
        elif recent["mean"] > 540:
            status = "偏长"
        else:
            status = "稳定"
        note = f"7天主睡眠均值 {hours:.1f} 小时"
    output.append(
        {
            "domain": "睡眠",
            "metric": "夜间主睡眠",
            "unit": "小时",
            "n_7d": recent["n"],
            "mean_7d": recent["mean"] / 60 if recent["mean"] is not None else None,
            "n_90d": baseline["n"],
            "mean_90d": baseline["mean"] / 60 if baseline["mean"] is not None else None,
            "status": status,
            "note": note,
        }
    )

    recent = window("stress_avg", 7)
    baseline = window("stress_avg", 90)
    status = "样本不足"
    note = f"7天 {recent['n']} 个观测，90天 {baseline['n']} 个观测"
    if recent["n"] >= 4 and baseline["n"] >= 10 and recent["mean"] is not None and baseline["mean"] is not None:
        delta = recent["mean"] - baseline["mean"]
        if delta >= 8 or recent["mean"] >= 50:
            status = "偏高"
        elif delta <= -8:
            status = "偏低"
        else:
            status = "稳定"
        note = f"较90日均值 {delta:+.1f} 分"
    output.append(
        {
            "domain": "压力",
            "metric": "日均压力",
            "unit": "分",
            "n_7d": recent["n"],
            "mean_7d": recent["mean"],
            "n_90d": baseline["n"],
            "mean_90d": baseline["mean"],
            "status": status,
            "note": note,
        }
    )

    recent = window("spo2_avg", 7)
    baseline = window("spo2_avg", 90)
    recent_min = window("spo2_min", 7)
    status = "样本不足"
    note = f"7天 {recent['n']} 个观测，90天 {baseline['n']} 个观测"
    if recent["n"] >= 4 and recent["mean"] is not None:
        if recent["mean"] < 95:
            status = "偏低"
        elif recent_min["min"] is not None and recent_min["min"] < 90:
            status = "需复核"
        else:
            status = "稳定"
        note = f"7日均值 {recent['mean']:.2f}%，期间最低 {recent_min['min'] if recent_min['min'] is not None else '—'}"
    output.append(
        {
            "domain": "血氧",
            "metric": "日均血氧",
            "unit": "%",
            "n_7d": recent["n"],
            "mean_7d": recent["mean"],
            "n_90d": baseline["n"],
            "mean_90d": baseline["mean"],
            "status": status,
            "note": note,
        }
    )

    latest_day = body.get("last_day")
    if latest_day:
        weight_date = parse_day(latest_day)
        age_days = (cutoff - weight_date).days
        status = "数据过期" if age_days > 90 else "已记录"
        output.append(
            {
                "domain": "体重",
                "metric": "体重",
                "unit": "kg",
                "n_7d": sum(1 for row in rows if (cutoff - row["date"]).days < 7 and finite_value(row.get("weight_kg")) is not None),
                "mean_7d": None,
                "n_90d": sum(1 for row in rows if (cutoff - row["date"]).days < 90 and finite_value(row.get("weight_kg")) is not None),
                "mean_90d": None,
                "status": status,
                "note": f"最后记录 {weight_date.isoformat()}，距截止日 {age_days} 天",
            }
        )
    return output


def build_anomalies(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    definitions = {
        "steps": ("步数", 600.0, 3.5),
        "active_calories_kcal": ("活动热量", 30.0, 3.5),
        "resting_hr": ("静息心率", 2.0, 3.5),
        "hr_avg": ("平均心率", 2.0, 3.5),
        "stress_avg": ("日均压力", 3.0, 3.5),
        "spo2_avg": ("日均血氧", 0.5, 3.5),
        "sleep_main_minutes": ("夜间主睡眠", 20.0, 3.5),
        "sleep_score": ("睡眠得分", 3.0, 3.5),
        "movement_bout_minutes": ("活动回合", 10.0, 3.5),
    }
    flags = []
    for field, (label, floor, threshold) in definitions.items():
        entries = sorted(
            (
                row["date"],
                float(row[field]),
            )
            for row in rows
            if finite_value(row.get(field)) is not None
        )
        days = [entry[0] for entry in entries]
        for index, (day, value) in enumerate(entries):
            lower = bisect.bisect_left(days, day - timedelta(days=90))
            baseline_values = [entry[1] for entry in entries[lower:index]]
            if len(baseline_values) < 14:
                continue
            baseline_median = statistics.median(baseline_values)
            mad = statistics.median(abs(item - baseline_median) for item in baseline_values)
            scale = max(1.4826 * mad, floor, abs(baseline_median) * 0.05)
            if scale <= 0:
                continue
            z_score = (value - baseline_median) / scale
            if abs(z_score) < threshold:
                continue
            flags.append(
                {
                    "date": day.isoformat(),
                    "metric": field,
                    "label": label,
                    "value": value,
                    "baseline_median_90d": baseline_median,
                    "scale": scale,
                    "robust_z": z_score,
                    "direction": "高" if z_score > 0 else "低",
                    "baseline_n": len(baseline_values),
                }
            )
    flags.sort(key=lambda row: (row["date"], abs(row["robust_z"])), reverse=True)
    return flags


def rank_values(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    index = 0
    while index < len(values):
        end = index
        while end + 1 < len(values) and values[order[end + 1]] == values[order[index]]:
            end += 1
        average_rank = (index + end) / 2 + 1
        for position in range(index, end + 1):
            ranks[order[position]] = average_rank
        index = end + 1
    return ranks


def spearman(values_x: list[float], values_y: list[float]) -> tuple[float, float, int] | None:
    if len(values_x) != len(values_y) or len(values_x) < 10:
        return None
    ranks_x = rank_values(values_x)
    ranks_y = rank_values(values_y)
    mean_x = statistics.fmean(ranks_x)
    mean_y = statistics.fmean(ranks_y)
    numerator = sum((x - mean_x) * (y - mean_y) for x, y in zip(ranks_x, ranks_y))
    denominator = math.sqrt(
        sum((x - mean_x) ** 2 for x in ranks_x)
        * sum((y - mean_y) ** 2 for y in ranks_y)
    )
    if denominator == 0:
        return None
    rho = numerator / denominator
    fisher = math.atanh(max(-0.999999, min(0.999999, rho))) * math.sqrt(len(values_x) - 3)
    p_value = math.erfc(abs(fisher) / math.sqrt(2))
    return rho, p_value, len(values_x)


def residual_map(rows: list[dict[str, Any]], field: str) -> dict[int, float]:
    entries = sorted(
        (row["date"], float(row[field]))
        for row in rows
        if finite_value(row.get(field)) is not None
    )
    days = [entry[0] for entry in entries]
    output = {}
    for index, (day, value) in enumerate(entries):
        lower = bisect.bisect_left(days, day - timedelta(days=14))
        upper = bisect.bisect_right(days, day + timedelta(days=14))
        neighborhood = [entry[1] for entry in entries[lower:upper]]
        if len(neighborhood) >= 7:
            output[date_number(day)] = value - statistics.median(neighborhood)
    return output


def pair_analysis(
    rows: list[dict[str, Any]],
    field_x: str,
    field_y: str,
    lag_days: int,
    label: str,
) -> dict[str, Any]:
    by_day = {row["date"]: row for row in rows}
    raw_pairs = []
    for day, row in by_day.items():
        other = by_day.get(day + timedelta(days=lag_days))
        if other is None:
            continue
        x_value = finite_value(row.get(field_x))
        y_value = finite_value(other.get(field_y))
        if x_value is not None and y_value is not None:
            raw_pairs.append((x_value, y_value))
    raw_result = spearman(
        [pair[0] for pair in raw_pairs],
        [pair[1] for pair in raw_pairs],
    )
    residual_x = residual_map(rows, field_x)
    residual_y = residual_map(rows, field_y)
    residual_pairs = []
    for day, x_value in residual_x.items():
        y_value = residual_y.get(
            date_number(parse_day(day) + timedelta(days=lag_days))
        )
        if y_value is not None:
            residual_pairs.append((x_value, y_value))
    residual_result = spearman(
        [pair[0] for pair in residual_pairs],
        [pair[1] for pair in residual_pairs],
    )
    return {
        "label": label,
        "lag_days": lag_days,
        "n_raw": raw_result[2] if raw_result else 0,
        "rho_raw": raw_result[0] if raw_result else None,
        "p_raw": raw_result[1] if raw_result else None,
        "n_residual": residual_result[2] if residual_result else 0,
        "rho_residual": residual_result[0] if residual_result else None,
        "p_residual": residual_result[1] if residual_result else None,
    }


def build_correlations(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    pairs = [
        ("steps", "sleep_main_minutes", "步数 ↔ 当晚主睡眠"),
        ("steps", "resting_hr", "步数 ↔ 静息心率"),
        ("steps", "stress_avg", "步数 ↔ 压力"),
        ("steps", "spo2_avg", "步数 ↔ 血氧"),
        ("sleep_main_minutes", "resting_hr", "主睡眠 ↔ 静息心率"),
        ("sleep_main_minutes", "stress_avg", "主睡眠 ↔ 压力"),
        ("sleep_main_minutes", "spo2_avg", "主睡眠 ↔ 血氧"),
        ("resting_hr", "stress_avg", "静息心率 ↔ 压力"),
        ("resting_hr", "spo2_avg", "静息心率 ↔ 血氧"),
        ("stress_avg", "spo2_avg", "压力 ↔ 血氧"),
    ]
    output = [
        pair_analysis(rows, field_x, field_y, 0, label)
        for field_x, field_y, label in pairs
    ]
    output.extend(
        [
            pair_analysis(rows, "sleep_main_minutes", "steps", 1, "主睡眠 → 次日步数"),
            pair_analysis(rows, "sleep_main_minutes", "resting_hr", 1, "主睡眠 → 次日静息心率"),
            pair_analysis(rows, "sleep_main_minutes", "stress_avg", 1, "主睡眠 → 次日压力"),
            pair_analysis(rows, "steps", "sleep_main_minutes", 1, "步数 → 次晚主睡眠"),
            pair_analysis(rows, "movement_bout_minutes", "sleep_main_minutes", 1, "活动回合 → 次晚主睡眠"),
        ]
    )
    return output


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def build_sleep_summary(rows: list[dict[str, Any]], quality: dict[str, Any]) -> dict[str, Any]:
    nights = [row for row in rows if finite_value(row.get("sleep_main_minutes")) is not None]
    durations = [float(row["sleep_main_minutes"]) for row in nights]
    scores = [float(row["sleep_score"]) for row in nights if finite_value(row.get("sleep_score")) is not None]
    bedtimes = [
        float(row["sleep_bed_clock"])
        for row in nights
        if finite_value(row.get("sleep_bed_clock")) is not None
    ]
    wake_times = [
        float(row["sleep_wake_clock"])
        for row in nights
        if finite_value(row.get("sleep_wake_clock")) is not None
    ]
    midpoints = [
        float(row["sleep_mid_clock"])
        for row in nights
        if finite_value(row.get("sleep_mid_clock")) is not None
    ]
    bands = {
        "under_6h": sum(value < 360 for value in durations),
        "6_to_7h": sum(360 <= value < 420 for value in durations),
        "7_to_9h": sum(420 <= value < 540 for value in durations),
        "over_9h": sum(value >= 540 for value in durations),
    }
    stage_days = [row for row in rows if finite_value(row.get("stage_deep_pct")) is not None]
    nap_days = [row for row in rows if (finite_value(row.get("sleep_nap_minutes")) or 0) > 0]
    nap_minutes = [float(row["sleep_nap_minutes"]) for row in nap_days]
    by_year: dict[int, dict[str, Any]] = {}
    for year in sorted({row["date"].year for row in nights}):
        subset = [row for row in nights if row["date"].year == year]
        by_year[year] = {
            "nights": len(subset),
            "duration": summarize(row.get("sleep_main_minutes") for row in subset),
            "score": summarize(row.get("sleep_score") for row in subset),
        }
    deep_700013 = summarize(row.get("sleep_main_deep_minutes") for row in nights)
    stage_deep = summarize(row.get("stage_deep_minutes") for row in stage_days)
    return {
        "nights": len(nights),
        "duration": summarize(durations),
        "score": summarize(scores),
        "bands": bands,
        "bedtime": summarize(bedtimes),
        "wake_time": summarize(wake_times),
        "midpoint": summarize(midpoints),
        "bedtime_sd_hours": statistics.pstdev(bedtimes) if len(bedtimes) > 1 else None,
        "midpoint_sd_hours": statistics.pstdev(midpoints) if len(midpoints) > 1 else None,
        "stage_days": len(stage_days),
        "stage_deep_pct": summarize(row.get("stage_deep_pct") for row in stage_days),
        "stage_light_pct": summarize(row.get("stage_light_pct") for row in stage_days),
        "stage_rem_pct": summarize(row.get("stage_rem_pct") for row in stage_days),
        "stage_wake_pct": summarize(row.get("stage_wake_pct") for row in stage_days),
        "deep_700013_minutes": deep_700013,
        "stage_deep_minutes": stage_deep,
        "nap_days": len(nap_days),
        "nap_minutes_on_nap_days": summarize(nap_minutes),
        "quality": quality,
        "by_year": by_year,
    }


def build_activity_summary(
    rows: list[dict[str, Any]],
    cutoff: date,
    movement_quality: dict[str, Any],
) -> dict[str, Any]:
    def window(days: int, offset: int = 0) -> tuple[date, date]:
        end = cutoff - timedelta(days=offset)
        return end - timedelta(days=days - 1), end

    current_28 = window_statement(rows, "steps", *window(28))
    previous_28 = window_statement(rows, "steps", *window(28, 28))
    current_90 = window_statement(rows, "steps", *window(90))
    current_365 = window_statement(rows, "steps", *window(365))
    previous_365 = window_statement(rows, "steps", *window(365, 365))
    calories_28 = window_statement(rows, "active_calories_kcal", *window(28))
    calories_90 = window_statement(rows, "active_calories_kcal", *window(90))
    steps = summarize(row.get("steps") for row in rows)
    calories = summarize(row.get("active_calories_kcal") for row in rows)
    ratio_outliers = []
    for row in rows:
        step_count = finite_value(row.get("steps"))
        distance_km = finite_value(row.get("distance_km"))
        if step_count is None or distance_km is None or step_count < 1000:
            continue
        ratio = distance_km * 1000 / step_count
        if ratio < 0.2 or ratio > 2.0:
            ratio_outliers.append(
                {
                    "date": row["date_text"],
                    "steps": step_count,
                    "distance_km": distance_km,
                    "meters_per_step": ratio,
                }
            )
    ratio_outliers.sort(key=lambda row: abs(row["meters_per_step"] - 0.75), reverse=True)
    return {
        "steps": steps,
        "calories": calories,
        "current_28": current_28,
        "previous_28": previous_28,
        "current_90": current_90,
        "current_365": current_365,
        "previous_365": previous_365,
        "calories_28": calories_28,
        "calories_90": calories_90,
        "ratio_outliers": ratio_outliers,
        "movement_quality": movement_quality,
    }


def load_point_stats(connection: sqlite3.Connection, cutoff: date) -> dict[str, Any]:
    cutoff_number = date_number(cutoff)
    spo2 = connection.execute(
        """
        SELECT COUNT(*), COUNT(DISTINCT record_day),
               SUM(value_num < 90), SUM(value_num < 85),
               MIN(value_num), MAX(value_num)
        FROM time_series_points
        WHERE type_id = 16 AND record_day <= ?
        """,
        (cutoff_number,),
    ).fetchone()
    heart = connection.execute(
        """
        SELECT COUNT(*), COUNT(DISTINCT record_day),
               SUM(value_num > 150), SUM(value_num < 45),
               MIN(value_num), MAX(value_num)
        FROM time_series_points
        WHERE type_id = 7 AND value_num BETWEEN 20 AND 250 AND record_day <= ?
        """,
        (cutoff_number,),
    ).fetchone()
    return {
        "spo2_points": int(spo2[0] or 0),
        "spo2_days": int(spo2[1] or 0),
        "spo2_below_90": int(spo2[2] or 0),
        "spo2_below_85": int(spo2[3] or 0),
        "spo2_min": spo2[4],
        "spo2_max": spo2[5],
        "heart_points": int(heart[0] or 0),
        "heart_days": int(heart[1] or 0),
        "heart_above_150": int(heart[2] or 0),
        "heart_below_45": int(heart[3] or 0),
        "heart_min": heart[4],
        "heart_max": heart[5],
    }


def load_database_metadata(database: Path, rows: list[dict[str, Any]]) -> dict[str, Any]:
    audit_path = database.parent / "audit.json"
    inventory_path = database.parent / "inventory.json"
    audit = json.loads(audit_path.read_text(encoding="utf-8")) if audit_path.is_file() else {}
    inventory = (
        json.loads(inventory_path.read_text(encoding="utf-8")) if inventory_path.is_file() else {}
    )
    raw_files = list((database.parent / "raw").rglob("*.json.gz")) if (database.parent / "raw").is_dir() else []
    return {
        "database_bytes": database.stat().st_size,
        "database_mb": database.stat().st_size / 1048576,
        "counts": audit.get("counts", {}),
        "integrity": audit.get("integrity"),
        "raw_pages": len(raw_files),
        "raw_bytes": sum(path.stat().st_size for path in raw_files),
        "inventory": inventory.get("summary", {}),
        "first_day": rows[0]["date"].isoformat() if rows else None,
        "last_day": rows[-1]["date"].isoformat() if rows else None,
    }


def fmt_number(value: Any, digits: int = 1) -> str:
    number = finite_value(value)
    if number is None:
        return "—"
    if digits == 0:
        return f"{number:,.0f}"
    return f"{number:,.{digits}f}"


def fmt_ratio(value: Any, digits: int = 1) -> str:
    number = finite_value(value)
    return "—" if number is None else f"{number * 100:.{digits}f}%"


def fmt_p(value: Any) -> str:
    number = finite_value(value)
    if number is None:
        return "—"
    if number < 0.001:
        return "<0.001"
    return f"{number:.3f}"


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        cells = [str(value).replace("|", "\\|") for value in row]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def daily_output_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "date": row.get("date_text"),
        "day": row.get("day"),
        "steps": row.get("steps"),
        "distance_km": row.get("distance_km"),
        "active_calories_kcal": row.get("active_calories_kcal"),
        "floors": row.get("floors"),
        "activity_minutes": row.get("activity_minutes"),
        "mid_high_intensity_min": row.get("mid_high_intensity_min"),
        "hr_min": row.get("hr_min"),
        "hr_max": row.get("hr_max"),
        "hr_avg": row.get("hr_avg"),
        "hr_samples": row.get("hr_samples"),
        "resting_hr": row.get("resting_hr"),
        "stress_min": row.get("stress_min"),
        "stress_max": row.get("stress_max"),
        "stress_avg": row.get("stress_avg"),
        "stress_samples": row.get("stress_samples"),
        "spo2_min": row.get("spo2_min"),
        "spo2_max": row.get("spo2_max"),
        "spo2_avg": row.get("spo2_avg"),
        "spo2_samples": row.get("spo2_samples"),
        "sleep_main_minutes": row.get("sleep_main_minutes"),
        "sleep_main_hours": (row.get("sleep_main_minutes") or 0) / 60
        if row.get("sleep_main_minutes") is not None
        else None,
        "sleep_main_start": row.get("sleep_main_start"),
        "sleep_main_end": row.get("sleep_main_end"),
        "sleep_bed_time": clock_text(row.get("sleep_bed_clock")),
        "sleep_wake_time": clock_text(row.get("sleep_wake_clock")),
        "sleep_mid_time": clock_text(row.get("sleep_mid_clock")),
        "sleep_score": row.get("sleep_score"),
        "sleep_efficiency_pct": row.get("sleep_efficiency_pct"),
        "sleep_main_deep_minutes": row.get("sleep_main_deep_minutes"),
        "sleep_main_deep_pct": row.get("sleep_main_deep_pct"),
        "sleep_nap_count": row.get("sleep_nap_count"),
        "sleep_nap_minutes": row.get("sleep_nap_minutes"),
        "sleep_total_with_naps": row.get("sleep_total_with_naps"),
        "stage_deep_pct": row.get("stage_deep_pct"),
        "stage_light_pct": row.get("stage_light_pct"),
        "stage_rem_pct": row.get("stage_rem_pct"),
        "stage_wake_pct": row.get("stage_wake_pct"),
        "sleep_minutes_recorded": row.get("sleep_minutes"),
        "workout_minutes_recorded": row.get("workout_minutes"),
        "movement_bout_sessions": row.get("movement_bout_sessions"),
        "movement_bout_minutes": row.get("movement_bout_minutes"),
        "weight_kg": row.get("weight_kg"),
        "body_fat_pct": row.get("body_fat_pct"),
        "bmi": row.get("bmi"),
        "height_cm": row.get("height_cm"),
    }


DAILY_OUTPUT_FIELDS = list(daily_output_row({}).keys())


PERIOD_OUTPUT_FIELDS = ["period", "days_with_any_record", "first_day", "last_day"]
for _field in PERIOD_FIELDS:
    PERIOD_OUTPUT_FIELDS.extend([f"{_field}_n", f"{_field}_mean"])
PERIOD_OUTPUT_FIELDS.extend(["spo2_min_lowest", "weight_kg_last"])
PERIOD_OUTPUT_FIELDS.extend(["sleep_efficiency_n", "sleep_efficiency_mean"])


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )


def build_outputs(
    output: Path,
    database: Path,
    rows: list[dict[str, Any]],
    cutoff: date,
    sleep_summary: dict[str, Any],
    activity_summary: dict[str, Any],
    body: dict[str, Any],
    special: dict[str, Any],
    point_stats: dict[str, Any],
    db_meta: dict[str, Any],
    coverage: list[dict[str, Any]],
    metrics: list[dict[str, Any]],
    monitor: list[dict[str, Any]],
    correlations: list[dict[str, Any]],
    anomalies: list[dict[str, Any]],
    yearly: list[dict[str, Any]],
    monthly: list[dict[str, Any]],
    weekly: list[dict[str, Any]],
    weekday: list[dict[str, Any]],
) -> dict[str, Any]:
    output.mkdir(parents=True, exist_ok=True)
    daily_rows = [daily_output_row(row) for row in rows]
    write_csv(output / "daily_panel.csv", daily_rows, DAILY_OUTPUT_FIELDS)
    write_csv(output / "coverage.csv", coverage, list(coverage[0].keys()) if coverage else ["field"])
    write_csv(output / "metric_summary.csv", metrics, list(metrics[0].keys()) if metrics else ["field"])
    write_csv(output / "correlations.csv", correlations, list(correlations[0].keys()) if correlations else ["label"])
    write_csv(output / "anomalies.csv", anomalies, list(anomalies[0].keys()) if anomalies else ["date", "metric"])
    write_csv(output / "yearly_summary.csv", yearly, PERIOD_OUTPUT_FIELDS)
    write_csv(output / "monthly_summary.csv", monthly, PERIOD_OUTPUT_FIELDS)
    write_csv(output / "weekly_summary.csv", weekly, PERIOD_OUTPUT_FIELDS)
    write_csv(output / "weekday_summary.csv", weekday, list(weekday[0].keys()))

    recent_90_start = cutoff - timedelta(days=89)
    recent_28_start = cutoff - timedelta(days=27)
    agent_fields = [
        "date",
        "steps",
        "active_calories_kcal",
        "hr_avg",
        "resting_hr",
        "stress_avg",
        "spo2_avg",
        "spo2_min",
        "sleep_main_hours",
        "sleep_score",
        "sleep_main_deep_pct",
        "stage_deep_pct",
        "stage_rem_pct",
        "movement_bout_minutes",
        "weight_kg",
    ]
    recent_90 = [
        {key: row[key] for key in agent_fields}
        for row in daily_rows
        if date.fromisoformat(row["date"]) >= recent_90_start
    ]
    recent_28 = [
        {key: row[key] for key in agent_fields}
        for row in daily_rows
        if date.fromisoformat(row["date"]) >= recent_28_start
    ]
    write_csv(output / "latest_90d.csv", recent_90, agent_fields)
    write_csv(output / "latest_28d.csv", recent_28, agent_fields)

    recent_body = [
        {
            "date": str(item["record_day"]),
            "weight_kg": item.get("weight_kg"),
            "body_fat_pct": item.get("body_fat_pct"),
            "bmi": item.get("bmi"),
            "height_cm": item.get("height_cm"),
            "muscle_mass_kg": item.get("muscle_mass_kg"),
            "body_score": item.get("body_score"),
        }
        for item in body.get("recent", [])
    ]
    baseline = {
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "analysis_cutoff": cutoff.isoformat(),
        "database": str(database),
        "database_meta": db_meta,
        "coverage": coverage,
        "metric_summary": metrics,
        "monitor": monitor,
        "correlations": correlations,
        "anomaly_count": len(anomalies),
        "recent_anomalies": anomalies[:20],
        "sleep": sleep_summary,
        "activity": activity_summary,
        "body": {
            "records": body["records"],
            "days": body["days"],
            "first_day": body["first_day"],
            "last_day": body["last_day"],
            "weight_values": body["weight_values"],
            "implausible_weight_count": body["implausible_weight_count"],
            "profile": body["profile"],
            "recent": recent_body,
            "years": body["years"],
        },
        "special": special,
        "point_stats": point_stats,
        "agent_guidance": {
            "default_context": "personal_baseline.json + latest_28d.csv or latest_90d.csv",
            "weekly_sync_analysis": "analyze the latest 14-28 days against the baseline, then refresh summaries monthly",
            "do_not_send": "raw/ or daily_panel.csv in full",
            "medical_boundary": "descriptive and screening signals only; not diagnosis or treatment advice",
        },
    }
    baseline_path = output / "personal_baseline.json"
    write_json(baseline_path, baseline)

    file_names = [
        "daily_panel.csv",
        "latest_28d.csv",
        "latest_90d.csv",
        "weekly_summary.csv",
        "monthly_summary.csv",
        "yearly_summary.csv",
        "coverage.csv",
        "metric_summary.csv",
        "correlations.csv",
        "anomalies.csv",
        "weekday_summary.csv",
        "personal_baseline.json",
    ]
    file_sizes = {
        name: (output / name).stat().st_size
        for name in file_names
        if (output / name).is_file()
    }
    return {
        "daily_rows": daily_rows,
        "baseline": baseline,
        "file_sizes": file_sizes,
    }


def percent_change(current: Any, previous: Any) -> float | None:
    current_value = finite_value(current)
    previous_value = finite_value(previous)
    if current_value is None or previous_value in (None, 0):
        return None
    return (current_value / previous_value - 1) * 100


def render_report(data: dict[str, Any]) -> str:
    cutoff = data["cutoff"]
    cutoff_text = cutoff.isoformat()
    rows = data["rows"]
    sleep = data["sleep_summary"]
    activity = data["activity_summary"]
    body = data["body"]
    special = data["special"]
    point_stats = data["point_stats"]
    db_meta = data["db_meta"]
    coverage = {item["field"]: item for item in data["coverage"]}
    metrics = {item["field"]: item for item in data["metric_summary"]}
    monitor = data["monitor"]
    correlations = data["correlations"]
    anomalies = data["anomalies"]
    yearly = data["yearly"]
    monthly = data["monthly"]
    weekday = data["weekday"]
    file_sizes = data["file_sizes"]

    steps = activity["steps"]
    current_28 = activity["current_28"]
    previous_28 = activity["previous_28"]
    current_90 = activity["current_90"]
    current_365 = activity["current_365"]
    previous_365 = activity["previous_365"]
    calories_28 = activity["calories_28"]
    calories_90 = activity["calories_90"]
    step_monitor = next((item for item in monitor if item["metric"] == "步数"), None)
    resting_monitor = next((item for item in monitor if item["metric"] == "静息心率"), None)
    stress_monitor = next((item for item in monitor if item["metric"] == "日均压力"), None)
    spo2_monitor = next((item for item in monitor if item["metric"] == "日均血氧"), None)
    sleep_nights_by_year: Counter[int] = Counter()
    sleep_under7_by_year: Counter[int] = Counter()
    for row in rows:
        minutes = finite_value(row.get("sleep_main_minutes"))
        if minutes is not None:
            year = row["date"].year
            sleep_nights_by_year[year] += 1
            if minutes < 420:
                sleep_under7_by_year[year] += 1
    sleep_year_note = "；".join(
        f"{year} 年 {sleep_under7_by_year[year] / sleep_nights_by_year[year] * 100:.1f}%"
        f"（{sleep_under7_by_year[year]}/{sleep_nights_by_year[year]} 夜）"
        for year in sorted(sleep_nights_by_year)
    )
    resting_dates = [
        row["date"]
        for row in rows
        if finite_value(row.get("resting_hr")) is not None
        and cutoff - timedelta(days=89) <= row["date"] <= cutoff
    ]
    resting_scope = "—"
    if resting_dates:
        first = min(resting_dates)
        last = max(resting_dates)
        resting_scope = f"{first:%Y-%m} 至 {last:%Y-%m}" if first.month != last.month or first.year != last.year else f"{first:%Y-%m}"
    sleep_duration = sleep["duration"]
    sleep_score = sleep["score"]
    nights = sleep["nights"]
    bands = sleep["bands"]
    stage_deep = sleep["stage_deep_pct"]
    stage_light = sleep["stage_light_pct"]
    stage_rem = sleep["stage_rem_pct"]
    stage_wake = sleep["stage_wake_pct"]
    latest_weight = body["recent"][-1] if body.get("recent") else None
    latest_bmi = finite_value(latest_weight.get("bmi")) if latest_weight else None
    if latest_bmi is None:
        bmi_class = "无可用 BMI"
    elif latest_bmi < 18.5:
        bmi_class = "低体重筛查范围"
    elif latest_bmi < 24:
        bmi_class = "正常范围"
    elif latest_bmi < 28:
        bmi_class = "超重筛查范围"
    else:
        bmi_class = "肥胖筛查范围"
    recent_weights = body.get("recent", [])
    weight_change = None
    weight_change_pct = None
    if len(recent_weights) >= 2:
        first_weight = finite_value(recent_weights[0].get("weight_kg"))
        last_weight = finite_value(recent_weights[-1].get("weight_kg"))
        if first_weight is not None and last_weight is not None:
            weight_change = last_weight - first_weight
            weight_change_pct = (last_weight / first_weight - 1) * 100 if first_weight else None

    def mean_cell(row: dict[str, Any], field: str, digits: int = 0) -> str:
        count = int(row.get(f"{field}_n") or 0)
        value = row.get(f"{field}_mean")
        return "—" if count == 0 or value is None else f"{fmt_number(value, digits)} ({count})"

    def change_text(current: dict[str, Any], previous: dict[str, Any]) -> str:
        change = percent_change(current.get("mean"), previous.get("mean"))
        return "—" if change is None else f"{change:+.1f}%"

    hr_28 = window_statement(rows, "hr_avg", cutoff - timedelta(days=27), cutoff)
    resting_hr_28 = window_statement(rows, "resting_hr", cutoff - timedelta(days=27), cutoff)

    lines: list[str] = []
    add = lines.append
    add("# 个人健康数据基线与首轮分析")
    add(
        f"> 分析截止：**{cutoff_text}**（数据库最后一天视为不完整，默认不计入）  \n"
        f"> 数据源：华为运动健康中国区私有云只读导出  \n"
        f"> 生成时间：{data['generated_at']}  \n"
        f"> 用途：个人长期趋势、异常监测和风险分层；不是医学诊断。"
    )
    add("## 一、先看结论")
    recent_7d_steps = step_monitor["mean_7d"] if step_monitor else None
    add(
        f"- **先检查数据量与传感器连续性。** 本地仓库约 "
        f"{fmt_number(db_meta['database_mb'], 0)} MB、"
        f"{fmt_number(db_meta['counts'].get('data_records', 0), 0)} 条原始记录；"
        f"分析面板 {len(rows):,} 天。心率、睡眠、压力、血氧的覆盖随时间波动，"
        "请以本报告的年度覆盖表和缺口清单为准。"
    )
    add(
        f"- **近期活动量是优先复核项。** 最近 7 天平均 "
        f"{fmt_number(recent_7d_steps, 0)} 步，28 天平均 {fmt_number(current_28.get('mean'), 0)} 步，"
        f"90 天平均 {fmt_number(current_90.get('mean'), 0)} 步；28 天较前 28 天 "
        f"{change_text(current_28, previous_28)}。需要先确认手机/手表是否持续佩戴，"
        "再判断是否是体力、疾病或生活节律变化。"
    )
    add(
        f"- **先看有效主睡眠夜的中位时长和 <7 小时占比。** {nights} 个有效主睡眠夜的中位时长 "
        f"{duration_text(sleep_duration.get('median'))}，"
        f"{bands['under_6h'] + bands['6_to_7h']} 夜（"
        f"{(bands['under_6h'] + bands['6_to_7h']) / nights * 100:.1f}%）少于 7 小时；"
        f"最近 7 天有记录的主睡眠均值 "
        f"{fmt_number(next((item['mean_7d'] for item in monitor if item['metric'] == '夜间主睡眠'), None), 1)} 小时 "
        f"（n={next((item['n_7d'] for item in monitor if item['metric'] == '夜间主睡眠'), 0)}）。"
    )
    add(
        f"- **静息心率和压力按当前监测阈值汇总如下。** 静息心率 90 天均值约 "
        f"{fmt_number(resting_monitor and resting_monitor['mean_90d'], 1)} bpm，"
        f"{resting_monitor and resting_monitor['note']}，窗口内有 "
        f"{resting_monitor and resting_monitor['n_90d']} 天观测，覆盖 {resting_scope}；"
        f"压力 90 天有 {stress_monitor and stress_monitor['n_90d']} 天观测。"
    )
    add(
        f"- **体重记录的新鲜度需要确认。** 最后体重记录是 "
        f"{parse_day(body['last_day']).isoformat() if body.get('last_day') else '—'}，"
        f"最新有效体重 {fmt_number(latest_weight.get('weight_kg') if latest_weight else None, 2)} kg，"
        f"BMI {fmt_number(latest_weight.get('bmi') if latest_weight else None, 1)}。"
        "如果距分析截止日期较久，在未重新测量的情况下，不应把旧体重或体脂率当作当前状态。"
    )
    add(
        "- **当前适合做个人趋势和预警，不适合直接做疾病预测。** 体检化验、血压、"
        "既往病史和症状仍缺失；没有这些标签，模型只能发现“偏离个人基线”，不能判断具体疾病。"
    )

    add("## 二、数据资产与可用性")
    counts = db_meta.get("counts", {})
    add(
        md_table(
            ["项目", "结果"],
            [
                ["数据库大小", f"{fmt_number(db_meta['database_mb'], 1)} MB"],
                ["数据完整性", str(db_meta.get("integrity") or "—")],
                ["原始记录", f"{fmt_number(counts.get('data_records', 0), 0)}"],
                ["时间序列采样点", f"{fmt_number(counts.get('time_series_points', 0), 0)}"],
                ["原始压缩响应", f"{db_meta['raw_pages']:,} 页 / {fmt_number(db_meta['raw_bytes'] / 1048576, 1)} MB"],
                ["分析日期范围", f"{db_meta.get('first_day')} 至 {db_meta.get('last_day')}"],
                ["日级分析行数", f"{len(rows):,}"],
            ],
        )
    )
    add("### 年度覆盖")
    year_rows = []
    for row in yearly:
        year_rows.append(
            [
                row["period"],
                f"{row['days_with_any_record']}",
                mean_cell(row, "steps", 0),
                mean_cell(row, "hr_avg", 1),
                mean_cell(row, "resting_hr", 1),
                mean_cell(row, "sleep_main_minutes", 1).replace(" (", " 分钟 (") if row.get("sleep_main_minutes_n") else "—",
                mean_cell(row, "stress_avg", 1),
                mean_cell(row, "spo2_avg", 2),
            ]
        )
    add(
        md_table(
            ["年份", "有记录天", "步数均值 (N)", "平均心率 (N)", "静息心率 (N)", "主睡眠均值 (N)", "压力 (N)", "血氧 (N)"],
            year_rows,
        )
    )
    add(
        "> 早期年份可能以手机活动记录为主，后期才进入多传感器阶段；"
        "不同年份的传感器覆盖不可直接横比。"
    )
    hr_coverage = coverage["hr_avg"]
    add("### 必须知道的覆盖缺口")
    add(
        f"- 动态心率全历史最长连续缺口：**{hr_coverage['longest_gap_days']} 天**"
        f"（{hr_coverage['longest_gap_start']} 至 {hr_coverage['longest_gap_end']}）。"
    )
    add(
        f"- 最近 90 天：心率/压力/血氧仅 **{coverage['hr_avg']['last_90']} 天**有值，"
        f"主睡眠 **{coverage['sleep_main_minutes']['last_90']} 夜**，不是连续 90 天。"
    )
    add(
        f"- 最近 365 天：动态心率 **{coverage['hr_avg']['last_365']} 天**，"
        f"主睡眠 **{coverage['sleep_main_minutes']['last_365']} 夜**。"
        "因此年度心率/睡眠均值容易被佩戴日选择偏倚。"
    )
    add(
        f"- 体重记录在 **{parse_day(body['last_day']).isoformat() if body.get('last_day') else '—'}** 后没有新增，"
        f"距今 {(cutoff - parse_day(body['last_day'])).days if body.get('last_day') else '—'} 天。"
    )
    add("### 数据质量判定")
    quality_rows = [
        [
            "睡眠效率",
            f"{sleep['quality'].get('efficiency_over_100', 0)} 条记录效率 >100%，"
            "属于设备占位值，已从分析中排除",
        ],
        [
            "超长睡眠",
            f"{sleep['quality'].get('excluded_long_sessions', 0)} 条 >960 分钟，"
            "主睡眠统计不纳入；原始数据保留",
        ],
        [
            "午睡混入",
            f"{sleep['nap_days']} 天存在额外短睡眠；已与夜间主睡眠拆分",
        ],
        [
            "体重异常",
            f"{body.get('implausible_weight_count', 0)} 条 <30 kg；历史记录还存在明显不同量程，"
            "不用于当前体重趋势",
        ],
        [
            "体脂率",
            "BIA 阻抗跨度很大，体重相同情况下体脂率可从 26% 跳到 39.2%，不能作为可靠趋势",
        ],
        [
            "活动记录",
            f"{activity['movement_quality'].get('sessions', 0):,} 个推导活动回合，"
            f"其中 {activity['movement_quality'].get('meaningful_sessions', 0):,} 个 ≥5 分钟；"
            "不是华为 App 中正式命名的运动记录",
        ],
        [
            "距离异常",
            f"{len(activity['ratio_outliers'])} 天出现步数与距离不匹配；"
            "步数优先于距离用于趋势",
        ],
        [
            "体检",
            f"只有 {special['totals'].get('手表健康检查快照', 0)} 条手表健康快照，"
            "不等于体检报告或化验单",
        ],
    ]
    add(md_table(["领域", "口径与处理"], quality_rows))

    add("## 三、活动、热量与生活节律")
    add(
        md_table(
            ["指标", "样本", "中位", "P5–P95", "均值"],
            [
                [
                    "步数/天",
                    f"{steps['n']:,}",
                    fmt_number(steps.get("median"), 0),
                    f"{fmt_number(steps.get('p05'), 0)} – {fmt_number(steps.get('p95'), 0)}",
                    fmt_number(steps.get("mean"), 0),
                ],
                [
                    "活动热量/天",
                    f"{activity['calories']['n']:,}",
                    fmt_number(activity["calories"].get("median"), 0),
                    f"{fmt_number(activity['calories'].get('p05'), 0)} – {fmt_number(activity['calories'].get('p95'), 0)}",
                    fmt_number(activity["calories"].get("mean"), 0),
                ],
            ],
        )
    )
    add(
        f"- 最近 28 天平均 **{fmt_number(current_28.get('mean'), 0)} 步/天**，"
        f"前 28 天 **{fmt_number(previous_28.get('mean'), 0)} 步/天**"
        f"（{change_text(current_28, previous_28)}）；90 天平均 **{fmt_number(current_90.get('mean'), 0)} 步/天**。"
    )
    recent_months = [row for row in monthly[-3:] if row.get("steps_mean") is not None]
    if recent_months:
        month_trend = " → ".join(
            f"{row['period']} {fmt_number(row['steps_mean'], 0)}"
            for row in recent_months
        )
        add(f"- 最近完整月份步数均值呈波动：{month_trend} 步/天；不要把一个月的升降当成持续趋势。")
    add(
        f"- 最近 7 天平均 **{fmt_number(recent_7d_steps, 0)} 步/天**，"
        f"约为 90 天基线的 **{fmt_number((recent_7d_steps / current_90['mean'] * 100) if recent_7d_steps is not None and current_90.get('mean') else None, 0)}%**。"
        "这是当前最值得先复核的统计信号。"
    )
    add(
        f"- 最近 28 天活动热量均值 **{fmt_number(calories_28.get('mean'), 0)} kcal/天**，"
        f"90 天 **{fmt_number(calories_90.get('mean'), 0)} kcal/天**；可与步数方向一起解读。"
    )
    year_values = [
        (str(row["period"]), row.get("steps_mean"))
        for row in yearly
        if row.get("steps_mean") is not None
    ]
    if len(year_values) >= 2:
        (previous_year, previous_steps), (current_year, current_steps) = year_values[-2:]
        add(
            f"- 以整年比较：{current_year} 年截至 {cutoff_text} 平均 "
            f"{fmt_number(current_steps, 0)} 步/天，{previous_year} 年为 "
            f"{fmt_number(previous_steps, 0)} 步/天。"
            "年度均值受佩戴覆盖和样本分布影响，不能仅凭均值下结论。"
        )
    add("### 星期节律")
    add(
        md_table(
            ["星期", "步数均值", "步数中位", "活动热量均值"],
            [
                [
                    row["weekday"],
                    fmt_number(row.get("steps_mean"), 0),
                    fmt_number(row.get("steps_median"), 0),
                    fmt_number(row.get("active_calories_mean"), 0),
                ]
                for row in weekday
            ],
        )
    )
    add(
        "工作日与周末的步数差异按本表解读；不要仅凭均值判断活动水平。"
    )
    weekday_now: dict[int, list[float]] = defaultdict(list)
    weekday_before: dict[int, list[float]] = defaultdict(list)
    for row in rows:
        value = finite_value(row.get("steps"))
        if value is None:
            continue
        age = (cutoff - row["date"]).days
        if age < 28:
            weekday_now[row["date"].weekday()].append(value)
        elif age < 56:
            weekday_before[row["date"].weekday()].append(value)
    weekday_changes = []
    for weekday_number in range(7):
        if weekday_now.get(weekday_number) and weekday_before.get(weekday_number):
            current_mean = statistics.fmean(weekday_now[weekday_number])
            previous_mean = statistics.fmean(weekday_before[weekday_number])
            weekday_changes.append((weekday_number, percent_change(current_mean, previous_mean)))
    declines = [f"周{'一二三四五六日'[day]} {change:+.0f}%" for day, change in weekday_changes if change is not None and change < 0]
    sunday_change = next((change for day, change in weekday_changes if day == 6), None)
    if declines:
        sunday_values = None
        for weekday_number, current_values in weekday_now.items():
            if weekday_number == 6 and weekday_before.get(weekday_number):
                sunday_values = (statistics.fmean(current_values), statistics.fmean(weekday_before[weekday_number]))
                break
        sunday_note = (
            f"周日为 {sunday_change:+.0f}%"
            f"（前期 {fmt_number(sunday_values[1], 0)} → 近期 {fmt_number(sunday_values[0], 0)}，前期基数较低）"
            if sunday_change is not None and sunday_values
            else "周日缺少对齐样本"
        )
        add(
            "最近 28 天与前 28 天按星期对齐后，"
            + "、".join(declines)
            + f"；{sunday_note}。可用于判断近期变化是否与周末效应有关。"
        )

    add("## 四、心率与压力")
    add(
        md_table(
            ["指标", "样本", "中位", "P5–P95", "均值", "最近 28 天均值"],
            [
                [
                    "静态/采样平均心率",
                    f"{metrics['hr_avg']['n']:,}",
                    fmt_number(metrics["hr_avg"].get("median"), 1),
                    f"{fmt_number(metrics['hr_avg'].get('p05'), 1)} – {fmt_number(metrics['hr_avg'].get('p95'), 1)}",
                    fmt_number(metrics["hr_avg"].get("mean"), 1),
                    f"{fmt_number(hr_28.get('mean'), 1)} (n={hr_28['n']})" if hr_28["mean"] is not None else "—",
                ],
                [
                    "静息心率",
                    f"{metrics['resting_hr']['n']:,}",
                    fmt_number(metrics["resting_hr"].get("median"), 1),
                    f"{fmt_number(metrics['resting_hr'].get('p05'), 1)} – {fmt_number(metrics['resting_hr'].get('p95'), 1)}",
                    fmt_number(metrics["resting_hr"].get("mean"), 1),
                    f"{fmt_number(resting_hr_28.get('mean'), 1)} (n={resting_hr_28['n']})" if resting_hr_28["mean"] is not None else "—",
                ],
            ],
        )
    )
    add(
        f"- 静息心率 90 天基线约 **{fmt_number(resting_monitor and resting_monitor['mean_90d'], 1)} bpm**，"
        f"但窗口内只有 **{resting_monitor and resting_monitor['n_90d']} 个日观测**（覆盖 {resting_scope}），"
        f"最近 7 天约 **{fmt_number(resting_monitor and resting_monitor['mean_7d'], 1)} bpm** "
        f"（n={resting_monitor and resting_monitor['n_7d']}，{resting_monitor and resting_monitor['note']}）。"
    )
    add(
        f"- 有 {sum(1 for row in rows if (finite_value(row.get('resting_hr')) or 0) >= 70)} 天日静息心率 ≥70 bpm，"
        f"{sum(1 for row in rows if (finite_value(row.get('resting_hr')) or 0) >= 80)} 天 ≥80 bpm；"
        "这些是统计描述，不能直接解释为疾病。"
    )
    add(
        "- 平均心率随年代上升的一部分原因可能是佩戴设备和采样时段变化，"
        "因此优先看静息心率，而不是把“全天采样平均”当作 24 小时平均心率。"
    )
    add(
        md_table(
            ["指标", "样本", "中位", "P5–P95", "最近 90 天均值"],
            [
                [
                    "日均压力",
                    f"{metrics['stress_avg']['n']:,}",
                    fmt_number(metrics["stress_avg"].get("median"), 1),
                    f"{fmt_number(metrics['stress_avg'].get('p05'), 1)} – {fmt_number(metrics['stress_avg'].get('p95'), 1)}",
                    f"{fmt_number(stress_monitor and stress_monitor['mean_90d'], 1)} (n={stress_monitor and stress_monitor['n_90d']})",
                ]
            ],
        )
    )
    add(
        f"- 压力日均值 ≥50 的天数：{sum(1 for row in rows if (finite_value(row.get('stress_avg')) or 0) >= 50)}；"
        f"≥60：{sum(1 for row in rows if (finite_value(row.get('stress_avg')) or 0) >= 60)}。"
        "压力分数是设备算法，不是临床量表。"
    )

    add("## 五、睡眠：主睡眠、午睡与分期")
    add(
        md_table(
            ["项目", "结果"],
            [
                ["有效主睡眠夜", f"{nights}"],
                ["主睡眠中位时长", duration_text(sleep_duration.get("median"))],
                ["P5–P95", f"{duration_text(sleep_duration.get('p05'))} – {duration_text(sleep_duration.get('p95'))}"],
                ["<6 小时", f"{bands['under_6h']} 夜（{bands['under_6h'] / nights * 100:.1f}%）"],
                ["6–7 小时", f"{bands['6_to_7h']} 夜（{bands['6_to_7h'] / nights * 100:.1f}%）"],
                ["7–9 小时", f"{bands['7_to_9h']} 夜（{bands['7_to_9h'] / nights * 100:.1f}%）"],
                ["≥9 小时", f"{bands['over_9h']} 夜（{bands['over_9h'] / nights * 100:.1f}%）"],
                ["睡眠得分中位", fmt_number(sleep_score.get("median"), 0)],
                ["入睡时间中位", clock_text(sleep["bedtime"].get("median"))],
                ["醒来时间中位", clock_text(sleep["wake_time"].get("median"))],
                ["睡眠中点中位", clock_text(sleep["midpoint"].get("median"))],
                ["入睡时间波动", f"约 ±{fmt_number(sleep.get('bedtime_sd_hours'), 1)} 小时（1 SD）"],
            ],
        )
    )
    add(
        f"- **{bands['under_6h'] + bands['6_to_7h']} / {nights} 夜少于 7 小时。**"
        f"分年度 <7 小时占比为 {sleep_year_note}；"
        "合并比例可能受早期年份样本量影响，睡眠质量仍受佩戴、作息和周末补觉影响。"
    )
    add(
        f"- 有记录的分期夜 {sleep['stage_days']} 个：深睡均值 "
        f"{fmt_number(stage_deep.get('mean'), 1)}%，浅睡 {fmt_number(stage_light.get('mean'), 1)}%，"
        f"REM {fmt_number(stage_rem.get('mean'), 1)}%，清醒 {fmt_number(stage_wake.get('mean'), 1)}%。"
    )
    add(
        f"- 华为 700013 明细的 deepPart 中位 "
        f"{fmt_number(sleep['deep_700013_minutes'].get('median'), 0)} 分钟，"
        f"而 type 9 分期重建的深睡中位 {fmt_number(sleep['stage_deep_minutes'].get('median'), 0)} 分钟；"
        "两套表示并不完全一致，深睡只适合看相对趋势，不适合追求某个绝对分钟数。"
    )
    add(
        f"- 有 {sleep['nap_days']} 天出现额外短睡眠，午睡中位约 "
        f"{fmt_number(sleep['nap_minutes_on_nap_days'].get('median'), 0)} 分钟。"
        "日级 `sleep_minutes` 原字段会把午睡加进当天睡眠，因此本报告主睡眠和午睡已经拆开。"
    )

    add("## 六、血氧、体温和特殊筛查")
    add(
        md_table(
            ["指标", "结果"],
            [
                ["日均血氧中位", f"{fmt_number(metrics['spo2_avg'].get('median'), 2)}%"],
                ["日均血氧 P5–P95", f"{fmt_number(metrics['spo2_avg'].get('p05'), 2)} – {fmt_number(metrics['spo2_avg'].get('p95'), 2)}%"],
                ["日最低血氧中位", f"{fmt_number(metrics['spo2_min'].get('median'), 0)}%"],
                [
                    "日最低 <90% 的天数",
                    f"{sum(1 for row in rows if (finite_value(row.get('spo2_min')) or 100) < 90)} / "
                    f"{metrics['spo2_min']['n']} 天（{sum(1 for row in rows if (finite_value(row.get('spo2_min')) or 100) < 90) / metrics['spo2_min']['n'] * 100:.1f}%）",
                ],
                ["原始采样点 <90%", f"{point_stats['spo2_below_90']:,} / {point_stats['spo2_points']:,}"],
                ["原始采样点 <85%", f"{point_stats['spo2_below_85']:,} / {point_stats['spo2_points']:,}"],
                [
                    "最近 7 天日均",
                    f"{fmt_number(spo2_monitor and spo2_monitor['mean_7d'], 2)}% (n={spo2_monitor and spo2_monitor['n_7d']})",
                ],
            ],
        )
    )
    add(
        "血氧是腕式设备的间歇采样，低值可能受运动、佩戴松动、末梢循环和环境光影响。"
        "出现反复低值或伴随呼吸困难时，应由医生结合规范血氧仪判断。"
    )
    temp = special.get("temperature", {})
    if temp:
        temp_text = "；".join(
            f"类型 {key}: n={value['n']}, {fmt_number(value.get('min'), 1)}–{fmt_number(value.get('max'), 1)}"
            for key, value in sorted(temp.items())
        )
        add(f"- 体温/皮温：{temp_text}。腕温不能替代核心体温或口腔体温。")
    add(
        "特殊筛查记录包括 "
        + "、".join(f"{name} {count} 条" for name, count in special["totals"].items() if count)
        + "。原始 `osaLevel`、`ppgIrregularHeartbeat` 的枚举含义未在本地仓库中确认，"
        "本报告不把它们解释成正常/异常或疾病诊断。"
    )

    add("## 七、体重、BMI 与身体成分")
    body_rows = [
        [
            item["date"] if "date" in item else parse_day(item["record_day"]).isoformat(),
            fmt_number(item.get("weight_kg"), 2),
            fmt_number(item.get("body_fat_pct"), 1),
            fmt_number(item.get("bmi"), 1),
            fmt_number(item.get("height_cm"), 0),
            fmt_number(item.get("body_score"), 0),
        ]
        for item in recent_weights
    ]
    add(md_table(["日期", "体重 kg", "体脂 %", "BMI", "身高 cm", "身体得分"], body_rows))
    add(
        f"- 最近一段记录从 {fmt_number(recent_weights[0].get('weight_kg') if recent_weights else None, 2)} kg "
        f"到 {fmt_number(recent_weights[-1].get('weight_kg') if recent_weights else None, 2)} kg；"
        f"变化 {fmt_number(weight_change, 2)} kg（{fmt_number(weight_change_pct, 1)}%）。"
        if recent_weights
        else "- 没有可用的近期体重记录。"
    )
    add(
        f"- 最近一条体重记录（{parse_day(body['last_day']).isoformat() if body.get('last_day') else '—'}）"
        f"的 BMI 为 {fmt_number(latest_bmi, 1)}；按中国成人 BMI 分类，结果为{bmi_class}。"
        "这只是筛查指标，需结合腰围、血压和代谢化验。"
    )
    add(
        "- 体脂率、肌肉量、内脏脂肪和身体得分来自 BIA；不同阶段或设备的阻抗可能明显变化，"
        "如果体脂率和肌肉量的跳变不符合体重变化幅度，当前不建议把这些字段用于预测。"
    )

    add("## 八、跨指标关系")
    corr_rows = [
        [
            item["label"],
            f"{item['n_raw']}",
            f"{item['rho_raw']:.3f}" if item["rho_raw"] is not None else "—",
            f"{item['n_residual']}",
            f"{item['rho_residual']:.3f}" if item["rho_residual"] is not None else "—",
            fmt_p(item["p_residual"]),
        ]
        for item in correlations
    ]
    add(
        md_table(
            ["关系", "原始 N", "原始 Spearman", "去趋势 N", "去趋势 Spearman", "去趋势 P 值"],
            corr_rows,
        )
    )
    add(
        "去趋势列使用每个人自身 29 天（±14 天）局部中位数残差，减少长期趋势和设备阶段造成的伪相关。"
        "当前相关系数较大的关系包括压力与静息心率、压力与主睡眠时长；"
        "P 值未作多重比较校正，也没有校正时间序列自相关，因此结果仅作探索，不能证明因果。"
    )

    add("## 九、个人监测快照")
    monitor_rows = [
        [
            item["domain"],
            item["metric"],
            f"{fmt_number(item['mean_7d'], 1)} (n={item['n_7d']})" if item["mean_7d"] is not None else "—",
            f"{fmt_number(item['mean_90d'], 1)} (n={item['n_90d']})" if item["mean_90d"] is not None else "—",
            item["status"],
            item["note"],
        ]
        for item in monitor
    ]
    add(md_table(["领域", "指标", "7 天 [n]", "90 天 [n]", "状态", "说明"], monitor_rows))
    add(
        "建议把“异常”定义为持续偏离个人基线，而不是单日波动："
        "活动连续 7 天低于 90 天基线 30%；静息心率连续 7 天高于基线 5 bpm；"
        "主睡眠连续 7 晚低于 6 小时；压力连续 7 天高于基线 8 分；"
        "血氧出现反复低于 90% 或伴随症状。任何一条触发都不等于诊断，只意味着需要人工复核。"
    )

    add("## 十、健康预测可行性")
    add(
        "| 层级 | 现在是否可行 | 结论 |\n"
        "| --- | --- | --- |\n"
        "| 个人基线、趋势、异常提醒 | 可行 | 以本地数据的实际覆盖为准，先看年度覆盖和缺口清单 |\n"
        "| 7–28 天睡眠/活动/静息心率预测 | 部分可行 | 传感器有缺口，先做缺失感知的预测，不补零 |\n"
        "| 疾病预测或风险评分 | 暂不可靠 | 缺少血压、血脂、血糖、肝肾功能、病史、症状和体检正文 |\n"
        "| 就医/用药建议 | 不适用 | 智能体只能提示复核，不能替代医生 |"
    )
    add(
        "下一步真正提升预测能力的，不是继续把更多原始采样点喂给模型，而是补齐静态资料和低频临床标签："
        "出生年份、性别、稳定身高、腰围、血压、血脂、空腹血糖/HbA1c、肝肾功能、"
        "既往病史、用药、吸烟饮酒、症状事件和体检报告正文。"
    )

    add("## 十一、AI 分析的成本与增量策略")
    size_rows = []
    labels = {
        "daily_panel.csv": "完整日级面板",
        "latest_28d.csv": "近 28 天小表",
        "latest_90d.csv": "近 90 天小表",
        "weekly_summary.csv": "周汇总",
        "monthly_summary.csv": "月汇总",
        "yearly_summary.csv": "年度汇总",
        "personal_baseline.json": "基线 JSON",
    }
    for name, label in labels.items():
        size = file_sizes.get(name)
        if size is not None:
            size_rows.append(
                [
                    label,
                    f"{size / 1024:.1f} KB",
                    f"约 {size / 4:,.0f} tokens（按 4 B/token 粗估，数字密集 CSV 实际可能更高）" if name.endswith(".csv") else "按 JSON 内容估算",
                ]
            )
    add(md_table(["文件", "大小", "粗略上下文成本"], size_rows))
    add(
        "- **默认不要让 AI 读完整 `daily_panel.csv` 或 `raw/`。**"
        "日常问题优先读 `personal_baseline.json` + `latest_28d.csv` 或 `latest_90d.csv`。"
    )
    add(
        "- 周更时只分析最近 14–28 天，加一份基线 JSON；月更时重算月度表；"
        "只有出现异常时才按指标查询原始细分数据。"
    )
    add(
        "- 首轮全量分析的成本高但一次性；后续增量分析通常只需要几 KB 的日级小表，"
        "不需要重复发送完整数据库或原始采样点。"
    )

    add("## 十二、下一步")
    add(
        "1. 确认手机/手表佩戴是否连续，尤其是覆盖率最低或缺口最长的时段。\n"
        "2. 在固定条件下重新测一次体重、腰围和静息心率；体重最好晨起空腹、同一秤、同一用户。\n"
        "3. 导入体检 PDF/图片/Excel 和化验数值，建立独立的 `medical_exams` 数据表。\n"
        "4. 增加血压、血脂、血糖、肝肾功能等低频指标；没有这些，无法做疾病风险预测。\n"
        "5. 连续佩戴至少 30 天后再建立新的传感器基线，并每周同步一次。"
    )

    add("## 附录：口径与文件")
    add(
        f"- 夜间主睡眠：同一天 `end_day` 的睡眠会话中，优先选择 700013、"
        "时长 120–960 分钟的最长会话；非主会话中 7–179 分钟的 700013 会话另计为午睡。\n"
        "- 睡眠分期：优先使用 type 9 的深睡/浅睡/REM/清醒区间聚合；"
        "分期百分比只在总分期时长 >0 时计算。\n"
        "- 活动回合：把 `workout_sessions` 中连续时间接近的片段合并，"
        "仅作为活动片段，不等同于正式运动记录；`sport_type` 保留原始数字，未强行映射中文名称。\n"
        "- 相关分析：Spearman 秩相关；去趋势相关使用每个人自身 29 天（±14 天）滚动中位数残差。\n"
        "- 体重：近期记录用于当前描述；明显不同量程或极端的历史值不进入当前体重趋势。\n"
        "- 统计异常：每个指标以该日期前 90 个日历日（含左边界、不含当日）内的已有观测作为基线，"
        "至少 14 个观测才计算；尺度为 max(1.4826×MAD、指标下限、基线中位数绝对值的 5%)；"
        "稳健 z = (当日值−基线中位数)/尺度，绝对值 ≥3.5 才进入 `anomalies.csv`。"
        "指标下限依次为步数 600、活动热量 30、静息心率 2、平均心率 2、压力 3、血氧 0.5、"
        "主睡眠 20 分钟、睡眠得分 3、活动回合 10；异常用于发现数据/行为偏离，不是疾病警报。"
    )
    add("生成文件：")
    add(
        "\n".join(
            f"- `{name}`"
            for name in (
                "daily_panel.csv",
                "latest_28d.csv",
                "latest_90d.csv",
                "weekly_summary.csv",
                "monthly_summary.csv",
                "yearly_summary.csv",
                "coverage.csv",
                "metric_summary.csv",
                "correlations.csv",
                "anomalies.csv",
                "weekday_summary.csv",
                "personal_baseline.json",
            )
        )
    )
    add(
        "> 本报告是个人数据统计与筛查，不构成诊断、处方或治疗建议。"
        "出现持续不适、明显低血氧、胸痛、晕厥、呼吸困难等情况，应使用正规医疗渠道。"
    )
    return "\n\n".join(lines) + "\n"


def parse_cli_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--cutoff",
        type=parse_cli_date,
        default=None,
        help="Inclusive analysis cutoff. Defaults to the day before the latest database day.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    database = args.database.resolve()
    output = args.output.resolve()
    if not database.is_file():
        raise SystemExit(f"Database not found: {database}")
    connection = connect_readonly(database)
    try:
        max_day = connection.execute("SELECT MAX(day) FROM daily_features").fetchone()[0]
        if max_day is None:
            raise SystemExit("No daily features found")
        latest_date = parse_day(int(max_day))
        cutoff = args.cutoff or (latest_date - timedelta(days=1))
        if cutoff > latest_date:
            raise SystemExit(f"Cutoff {cutoff} is after last database day {latest_date}")
        daily = load_daily(connection, cutoff)
        sleep, sleep_quality = load_sleep(connection, cutoff)
        movement, movement_quality = load_movement(connection, cutoff)
        rows = merge_panel(daily, sleep, movement)
        body = load_body(connection, cutoff)
        special = load_special(connection, cutoff)
        point_stats = load_point_stats(connection, cutoff)
    finally:
        connection.close()
    if not rows:
        raise SystemExit("No rows to analyze")
    db_meta = load_database_metadata(database, rows)
    coverage = build_coverage(rows, cutoff)
    metrics = build_metric_summary(rows, cutoff)
    monitor = build_monitor(rows, cutoff, body)
    correlations = build_correlations(rows)
    anomalies = build_anomalies(rows)
    yearly = build_period_rows(rows, "year")
    monthly = build_period_rows(rows, "month")
    weekly = build_period_rows(rows, "week")
    weekday = build_weekday(rows)
    sleep_summary = build_sleep_summary(rows, sleep_quality)
    activity_summary = build_activity_summary(rows, cutoff, movement_quality)
    data = {
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "cutoff": cutoff,
        "database": database,
        "output": output,
        "rows": rows,
        "body": body,
        "special": special,
        "point_stats": point_stats,
        "db_meta": db_meta,
        "coverage": coverage,
        "metric_summary": metrics,
        "monitor": monitor,
        "correlations": correlations,
        "anomalies": anomalies,
        "yearly": yearly,
        "monthly": monthly,
        "weekly": weekly,
        "weekday": weekday,
        "sleep_summary": sleep_summary,
        "activity_summary": activity_summary,
    }
    built = build_outputs(
        output,
        database,
        rows,
        cutoff,
        sleep_summary,
        activity_summary,
        body,
        special,
        point_stats,
        db_meta,
        coverage,
        metrics,
        monitor,
        correlations,
        anomalies,
        yearly,
        monthly,
        weekly,
        weekday,
    )
    data["file_sizes"] = built["file_sizes"]
    report = render_report(data)
    report_path = output / "PERSONAL_HEALTH_BASELINE.md"
    report_path.write_text(report, encoding="utf-8")
    print(f"Report: {report_path}")
    print(f"Analyzed rows: {len(rows):,}; cutoff: {cutoff.isoformat()}")
    print(f"Sleep nights: {sleep_summary['nights']}; anomalies: {len(anomalies):,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
