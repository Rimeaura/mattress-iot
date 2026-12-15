"""夜间睡眠环境报告：后端算事实，大模型只写文字。

设计原则：

1. 指标、评分、问题清单、证据链全部由后端用确定性规则计算，模型不得改动数字；
2. 模型输出中的数字必须能在事实里找到，出现臆造指标（血氧、睡眠分期等）就整体降级；
3. 未配置密钥、调用失败、返回不合规时，接口照常返回，只是 ``generated_by = "rules"``。

这样报告在答辩现场断网也能用，接入模型只是把措辞变得更自然。
"""

import json
import logging
import os
import re
from datetime import date as Date
from datetime import datetime, time, timedelta, timezone
from statistics import mean
from time import monotonic

import httpx

from . import storage

logger = logging.getLogger("iot.report")

# 夜间窗口：前一日 18:00 到今天 08:00（本地时区）
NIGHT_START_HOUR = 18
NIGHT_END_HOUR = 8
# 上报周期，用于估算数据覆盖率
ENV_PERIOD_SEC = 30
BED_PERIOD_SEC = 2
ACCEL_PERIOD_SEC = 2
# 低于该覆盖率不给评分，避免用半截数据下结论
MIN_COVERAGE = 0.5
MIN_IN_BED_SEC = 1800
# 规则文案可能是大模型限流/断网时的一次性降级结果，只短时缓存，给后续重试留机会
RULES_CACHE_TTL_SEC = 600
# 未配置密钥时规则文案是确定性的，可以长期缓存；其他降级原因才需要 TTL
NO_KEY_ERROR = "未配置 GLM_API_KEY"
# 判定阈值，与 /env/comfort 保持一致
TEMP_IDEAL = (18.0, 26.0)
TEMP_HOT = 27.0
LIGHT_DARK_MAX = 10.0
BUCKET_SEC = 1800
# 免费额度的模型白名单与并发限制因账号而异，主模型被限流时按顺序换用备用模型
GLM_FALLBACKS = ("glm-4-flash", "glm-4.5-flash")
# 免费模型排队严重，单模型超时不宜过长，否则一次报告就能拖过前端的请求超时
LLM_TIMEOUT_SEC = 15.0
# 所有模型都没有响应时的总时限，保证接口能赶在前端超时之前降级为规则文案
LLM_TOTAL_BUDGET_SEC = 28.0

# 模型不得出现的臆造指标（本项目没有这些传感器）
BANNED_WORDS = (
    "血氧", "心率", "呼吸率", "呼吸暂停", "睡眠分期", "深睡", "浅睡", "REM",
    "CO2", "CO₂", "体温", "做梦", "卡路里",
)


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def _local_tz():
    return datetime.now().astimezone().tzinfo


def _utc_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _parse(value) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _night_window(report_date: Date) -> tuple[datetime, datetime]:
    tz = _local_tz()
    start = datetime.combine(report_date - timedelta(days=1), time(NIGHT_START_HOUR), tzinfo=tz)
    end = datetime.combine(report_date, time(NIGHT_END_HOUR), tzinfo=tz)
    return start, end


def _duration_text(seconds) -> str:
    seconds = int(max(0, seconds or 0))
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours and minutes:
        return f"{hours} 小时 {minutes} 分"
    if hours:
        return f"{hours} 小时"
    return f"{minutes} 分"


def _round(value, digits=1):
    if value is None:
        return None
    return round(float(value), digits)


def _clip(intervals: list[tuple[datetime, datetime]], start, end):
    result = []
    for begun, finished in intervals:
        low = max(begun, start)
        high = min(finished, end)
        if high > low:
            result.append((low, high))
    return result


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 6:
        return None
    mx, my = mean(xs), mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = sum((x - mx) ** 2 for x in xs) ** 0.5
    dy = sum((y - my) ** 2 for y in ys) ** 0.5
    if dx == 0 or dy == 0:
        return None
    return num / (dx * dy)


def _resolve_env_device(explicit: str | None, start: str, end: str) -> str | None:
    """没有指定环境设备时，取窗口内有数据、且最近上报的那台。"""
    if explicit:
        return explicit
    for item in storage.query_devices():
        if item.get("has_env"):
            return item["device_id"]
    return None


def _find_role_device(group: str, suffix: str) -> str | None:
    wanted = f"{group}{suffix}"
    for item in storage.query_devices():
        if item["device_id"] == wanted:
            return wanted
    return None


# --------------------------------------------------------------------------
# 事实计算
# --------------------------------------------------------------------------

def _collect_core(device_id: str, report_date: Date, now: datetime) -> dict:
    """只算基础指标，供基线使用。"""
    group = storage.bed_group(device_id)
    start, end = _night_window(report_date)
    end = min(end, now)
    if end <= start:
        return {}
    start_text, end_text = _utc_text(start), _utc_text(end)
    sessions = storage.bed_event_list("BED_SESSION", start_text, end_text, group=group)
    motions = storage.bed_event_list("MOTION_SEGMENT", start_text, end_text, group=group)

    in_bed = []
    out_bed = 0
    for item in sessions:
        begun = _parse(item["start_time"])
        finished = _parse(item["end_time"]) or end
        if begun is None:
            continue
        if item["state"] == "OUT_BED":
            if begun >= start:
                out_bed += 1
            continue
        in_bed.extend(_clip([(begun, finished)], start, end))
    in_bed_sec = sum((b - a).total_seconds() for a, b in in_bed)
    return {
        "in_bed_sec": in_bed_sec,
        "out_of_bed_count": out_bed,
        "motion_segments": len(motions),
        "motion_per_hour": len(motions) / (in_bed_sec / 3600) if in_bed_sec else None,
    }


def _baseline(device_id: str, report_date: Date, now: datetime) -> dict:
    """最近 7 晚的均值，作为“较基线”的参照。"""
    values = {"in_bed_sec": [], "out_of_bed_count": [], "motion_per_hour": []}
    used = 0
    for offset in range(1, 8):
        core = _collect_core(device_id, report_date - timedelta(days=offset), now)
        if not core or not core.get("in_bed_sec"):
            continue
        used += 1
        for key in values:
            value = core.get(key)
            if value is not None:
                values[key].append(value)
    return {
        "nights": used,
        "in_bed_sec": int(mean(values["in_bed_sec"])) if values["in_bed_sec"] else None,
        "out_of_bed_count": _round(mean(values["out_of_bed_count"])) if values["out_of_bed_count"] else None,
        "motion_per_hour": _round(mean(values["motion_per_hour"])) if values["motion_per_hour"] else None,
    }


def _bucket_series(start, end, env_points, motion_starts) -> dict:
    """按 30 分钟分桶，计算温度/光照与体动次数的相关系数。"""
    buckets = max(1, int((end - start).total_seconds() // BUCKET_SEC) + 1)
    temps: list[list[float]] = [[] for _ in range(buckets)]
    lights: list[list[float]] = [[] for _ in range(buckets)]
    counts = [0] * buckets
    for point in env_points:
        ts = _parse(point.get("ts"))
        if ts is None:
            continue
        index = int((ts - start).total_seconds() // BUCKET_SEC)
        if not 0 <= index < buckets:
            continue
        temp = point.get("temperature")
        if temp is not None and temp > -900:
            temps[index].append(float(temp))
        light = point.get("light")
        if light is not None and light >= 0:
            lights[index].append(float(light))
    for ts in motion_starts:
        index = int((ts - start).total_seconds() // BUCKET_SEC)
        if 0 <= index < buckets:
            counts[index] += 1

    temp_pairs = [(mean(t), counts[i]) for i, t in enumerate(temps) if t]
    light_pairs = [(mean(v), counts[i]) for i, v in enumerate(lights) if v]
    return {
        "temperature_motion": _round(_pearson([x for x, _ in temp_pairs], [y for _, y in temp_pairs]), 2),
        "light_motion": _round(_pearson([x for x, _ in light_pairs], [y for _, y in light_pairs]), 2),
        "buckets": buckets,
    }


def _collect_facts(device_id: str, report_date: Date, env_device_id: str | None, now: datetime) -> dict:
    group = storage.bed_group(device_id)
    start, end = _night_window(report_date)
    requested_end = end
    partial = now < end
    end = min(end, now)
    if end <= start:
        raise ValueError("该日期还没有数据")
    start_text, end_text = _utc_text(start), _utc_text(end)

    sessions = storage.bed_event_list("BED_SESSION", start_text, end_text, group=group)
    motions = storage.bed_event_list("MOTION_SEGMENT", start_text, end_text, group=group)
    alerts = storage.bed_event_list("ALERT", start_text, end_text, group=group)

    in_bed: list[tuple[datetime, datetime]] = []
    out_bed: list[tuple[datetime, datetime]] = []
    for item in sessions:
        begun = _parse(item["start_time"])
        finished = _parse(item["end_time"]) or end
        if begun is None:
            continue
        for low, high in _clip([(begun, finished)], start, end):
            (out_bed if item["state"] == "OUT_BED" else in_bed).append((low, high))

    in_bed_sec = sum((b - a).total_seconds() for a, b in in_bed)
    out_bed_sec = sum((b - a).total_seconds() for a, b in out_bed)
    motion_starts = [ts for ts in (_parse(item["start_time"]) for item in motions) if ts]
    motion_starts.sort()
    peaks = [item["peak_mg"] for item in motions if item.get("peak_mg") is not None]

    longest_still = 0.0
    for low, high in in_bed:
        marks = [low] + [ts for ts in motion_starts if low <= ts <= high] + [high]
        for a, b in zip(marks, marks[1:]):
            longest_still = max(longest_still, (b - a).total_seconds())

    alert_map: dict[str, dict] = {}
    for item in alerts:
        begun = _parse(item["start_time"])
        finished = _parse(item["end_time"]) or end
        if begun is None:
            continue
        for low, high in _clip([(begun, finished)], start, end):
            entry = alert_map.setdefault(item["reason"] or "UNKNOWN", {"count": 0, "duration_sec": 0.0})
            entry["count"] += 1
            entry["duration_sec"] += (high - low).total_seconds()

    if not sessions and not motions:
        raise ValueError("该日期还没有数据")

    env_device = _resolve_env_device(env_device_id, start_text, end_text)
    env = storage.env_stats(env_device, start_text, end_text) if env_device else None
    env_points = storage.env_points(env_device, start_text, end_text) if env_device else []

    elapsed = (end - start).total_seconds()
    pressure_device = _find_role_device(group, "-pressure")
    accel_device = _find_role_device(group, "-accel")
    coverage = {}
    if pressure_device:
        coverage["bed"] = min(1.0, storage.count_marker(pressure_device, "bed_state", start_text, end_text) * BED_PERIOD_SEC / elapsed)
    if accel_device:
        coverage["accel"] = min(1.0, storage.count_marker(accel_device, "motion_state", start_text, end_text) * ACCEL_PERIOD_SEC / elapsed)
    if env_device:
        coverage["env"] = min(1.0, (env["total"] if env else 0) * ENV_PERIOD_SEC / elapsed)
    overall_coverage = min(coverage.values()) if coverage else 0.0

    baseline = _baseline(device_id, report_date, now)
    bucket = _bucket_series(start, end, env_points, motion_starts)

    hot_points = [
        _parse(point["ts"]) for point in env_points
        if point.get("temperature") is not None and point["temperature"] > TEMP_HOT
    ]
    hot_points = [ts for ts in hot_points if ts]

    dark_ratio = None
    if env and env.get("light_count"):
        dark_ratio = env["light_dark_count"] / env["light_count"]

    nights = 0
    for text in storage.distinct_bed_dates(group):
        try:
            day = datetime.fromisoformat(text).replace(tzinfo=timezone.utc).astimezone(_local_tz()).date()
        except ValueError:
            continue
        if day <= report_date:
            nights += 1

    metrics = {
        "in_bed_sec": int(in_bed_sec),
        "in_bed_text": _duration_text(in_bed_sec),
        "in_bed_sessions": len(in_bed),
        "out_of_bed_count": len(out_bed),
        "out_of_bed_sec": int(out_bed_sec),
        "motion_segments": len(motions),
        "motion_per_hour": _round(len(motions) / (in_bed_sec / 3600)) if in_bed_sec else None,
        "motion_peak_mg": max(peaks) if peaks else None,
        "longest_still_sec": int(longest_still),
        "temperature": {
            "avg": _round(env["temp_avg"]) if env else None,
            "min": _round(env["temp_min"]) if env else None,
            "max": _round(env["temp_max"]) if env else None,
        },
        "humidity_avg": _round(env["humid_avg"]) if env else None,
        "light_avg": _round(env["light_avg"]) if env and env.get("light_avg") is not None else None,
        "light_dark_ratio": _round(dark_ratio, 2),
        "alerts": [
            {"reason": reason, "count": entry["count"], "duration_sec": int(entry["duration_sec"])}
            for reason, entry in sorted(alert_map.items(), key=lambda kv: -kv[1]["duration_sec"])
        ],
        "sensor_fault_count": env["sensor_fault_count"] if env else None,
        "env_abnormal_count": env["env_abnormal_count"] if env else None,
    }

    compare = {
        "in_bed_sec_delta": int(in_bed_sec - baseline["in_bed_sec"]) if baseline["in_bed_sec"] is not None else None,
        "out_of_bed_count_delta": (
            metrics["out_of_bed_count"] - baseline["out_of_bed_count"]
            if baseline["out_of_bed_count"] is not None else None
        ),
        "motion_ratio": (
            _round(metrics["motion_per_hour"] / baseline["motion_per_hour"], 2)
            if metrics["motion_per_hour"] and baseline["motion_per_hour"] else None
        ),
    }

    return {
        "group": group,
        "start": start,
        "end": end,
        "requested_end": requested_end,
        "partial": partial,
        "env_device": env_device,
        "window": {"start": _utc_text(start), "end": _utc_text(end)},
        "metrics": metrics,
        "baseline": baseline,
        "compare": compare,
        "bucket": bucket,
        "hot_points": hot_points,
        "coverage": {key: _round(value, 2) for key, value in coverage.items()},
        "coverage_overall": overall_coverage,
        "nights": nights,
        "env_stats": env or {},
    }


# --------------------------------------------------------------------------
# 评分与问题清单
# --------------------------------------------------------------------------

def _score(facts: dict) -> tuple[int | None, list[dict]]:
    metrics = facts["metrics"]
    baseline = facts["baseline"]
    coverage = facts["coverage_overall"]
    if coverage < MIN_COVERAGE or metrics["in_bed_sec"] < MIN_IN_BED_SEC:
        return None, []

    breakdown = []

    def penalty(name: str, value: float):
        if value > 0:
            breakdown.append({"item": name, "penalty": round(value, 1)})

    per_hour = metrics["motion_per_hour"] or 0
    reference = baseline["motion_per_hour"] or 4
    penalty("体动偏多", min(25.0, max(0.0, per_hour - reference) * 3))
    penalty("离床次数", min(20.0, metrics["out_of_bed_count"] * 4))

    temp_avg = metrics["temperature"]["avg"]
    if temp_avg is not None:
        low, high = TEMP_IDEAL
        deviation = max(high - temp_avg, temp_avg - low, 0)
        penalty("室温偏离舒适区", min(20.0, deviation * 8))
        if metrics["temperature"]["max"] and metrics["temperature"]["max"] > TEMP_HOT:
            penalty("峰值室温过高", 5)

    if metrics["light_dark_ratio"] is not None:
        penalty("睡眠时段光照", min(15.0, (1 - metrics["light_dark_ratio"]) * 15))
    penalty("数据覆盖不足", min(20.0, (1 - coverage) * 20))

    score = int(max(0, min(100, 100 - sum(item["penalty"] for item in breakdown))))
    return score, breakdown


def _issue(issue_id: str, title: str, window, detail: str, confidence: float,
           evidence: str, suggestion: str) -> dict:
    return {
        "id": issue_id,
        "title": title,
        "window": window,
        "detail": detail,
        "confidence": round(confidence, 2),
        "evidence": evidence,
        "suggestion": suggestion,
    }


def _issues(facts: dict, score) -> tuple[list[dict], list[dict]]:
    metrics = facts["metrics"]
    baseline = facts["baseline"]
    compare = facts["compare"]
    hot_points = facts["hot_points"]
    tz = _local_tz()

    def clock(value: datetime) -> str:
        return value.astimezone(tz).strftime("%H:%M")

    issues: list[dict] = []
    evidence: list[dict] = []

    temp = metrics["temperature"]
    if temp["max"] is not None and temp["max"] > TEMP_HOT:
        window = None
        if hot_points:
            window = {"start": _utc_text(min(hot_points)), "end": _utc_text(max(hot_points))}
        correlation = facts["bucket"]["temperature_motion"]
        detail = (
            f"夜间室温最高 {temp['max']:.1f} ℃，均值 {temp['avg']:.1f} ℃，"
            f"超过 {TEMP_HOT:.0f} ℃ 的时段为 "
            f"{clock(min(hot_points))}–{clock(max(hot_points))}。"
            if hot_points and temp["avg"] is not None
            else f"夜间室温最高 {temp['max']:.1f} ℃，高于舒适上限 {TEMP_IDEAL[1]:.0f} ℃。"
        )
        if correlation is not None and abs(correlation) >= 0.5:
            detail += f"该时段体动与室温的相关系数为 {correlation:.2f}，两段变化同步。"
        evidence.append({
            "id": "E-TEMP",
            "metric": "temperature",
            "window": window,
            "summary": f"均值 {temp['avg']} ℃，最低 {temp['min']} ℃，最高 {temp['max']} ℃",
            "values": {"avg": temp["avg"], "min": temp["min"], "max": temp["max"],
                       "correlation_with_motion": correlation},
        })
        issues.append(_issue(
            "P-01",
            "夜间室温偏高",
            window,
            detail,
            0.8 if correlation is not None and abs(correlation) >= 0.5 else 0.65,
            "E-TEMP",
            "睡前把室温降到 26 ℃ 以下，或提前 30 分钟开风扇/空调。",
        ))
    elif temp["min"] is not None and temp["min"] < TEMP_IDEAL[0]:
        evidence.append({
            "id": "E-TEMP",
            "metric": "temperature",
            "window": None,
            "summary": f"均值 {temp['avg']} ℃，最低 {temp['min']} ℃",
            "values": {"avg": temp["avg"], "min": temp["min"], "max": temp["max"]},
        })
        issues.append(_issue(
            "P-01", "夜间室温偏低", None,
            f"夜间室温最低 {temp['min']:.1f} ℃，低于舒适下限 {TEMP_IDEAL[0]:.0f} ℃，容易在凌晨被冷醒。",
            0.6, "E-TEMP", "适当提高室温或增加保暖，避免凌晨温度继续下降。",
        ))

    per_hour = metrics["motion_per_hour"]
    ratio = compare["motion_ratio"]
    if per_hour is not None and ratio is not None and ratio >= 1.3 and metrics["motion_segments"] >= 3:
        evidence.append({
            "id": "E-MOTION",
            "metric": "motion",
            "window": None,
            "summary": f"体动 {metrics['motion_segments']} 段，约 {per_hour} 次/小时；基线 {baseline['motion_per_hour']} 次/小时",
            "values": {"segments": metrics["motion_segments"], "per_hour": per_hour,
                       "baseline_per_hour": baseline["motion_per_hour"], "ratio": ratio},
        })
        issues.append(_issue(
            "P-02", "体动比平时明显偏多", None,
            f"整晚体动 {metrics['motion_segments']} 段，约 {per_hour} 次/小时，是近 {baseline['nights']} 晚基线"
            f"（{baseline['motion_per_hour']} 次/小时）的 {ratio} 倍，说明睡眠被多次打断。",
            0.75, "E-MOTION", "优先排查室温、噪声与床面舒适度，必要时调整风扇档位。",
        ))

    delta = compare["out_of_bed_count_delta"]
    if metrics["out_of_bed_count"] >= 2 and (delta is None or delta >= 1):
        evidence.append({
            "id": "E-OUT",
            "metric": "out_of_bed",
            "window": None,
            "summary": f"离床 {metrics['out_of_bed_count']} 次，累计 {_duration_text(metrics['out_of_bed_sec'])}",
            "values": {"count": metrics["out_of_bed_count"], "duration_sec": metrics["out_of_bed_sec"],
                       "baseline": baseline["out_of_bed_count"]},
        })
        issues.append(_issue(
            "P-03", "离床次数偏多", None,
            f"整晚离床 {metrics['out_of_bed_count']} 次，累计离开 {_duration_text(metrics['out_of_bed_sec'])}"
            + (f"，比基线多 {delta} 次。" if delta and delta > 0 else "。"),
            0.7, "E-OUT", "睡前减少饮水量，并把夜灯调到不刺眼的亮度。",
        ))

    dark = metrics["light_dark_ratio"]
    if dark is not None and dark < 0.7 and metrics["in_bed_sec"] > 0:
        evidence.append({
            "id": "E-LIGHT",
            "metric": "light",
            "window": None,
            "summary": f"睡眠时段暗环境占比 {dark:.0%}，平均照度 {metrics['light_avg']} lux",
            "values": {"dark_ratio": dark, "avg": metrics["light_avg"]},
        })
        issues.append(_issue(
            "P-04", "睡眠时段光照偏亮", None,
            f"在床期间只有 {dark:.0%} 的时间处于暗环境（≤{LIGHT_DARK_MAX:.0f} lux），"
            f"平均照度 {metrics['light_avg']} lux，可能影响入睡速度。",
            0.7, "E-LIGHT", "睡前关掉直射光源，或换成低亮度暖光灯。",
        ))

    alerts = metrics["alerts"]
    if alerts:
        reason = alerts[0]
        evidence.append({
            "id": "E-ALERT",
            "metric": "alert",
            "window": None,
            "summary": f"{reason['reason']} 共 {reason['count']} 段，累计 {_duration_text(reason['duration_sec'])}",
            "values": reason,
        })
        issues.append(_issue(
            "P-05", f"设备报告异常：{reason['reason']}", None,
            f"整晚触发 {reason['count']} 段告警，累计 {_duration_text(reason['duration_sec'])}。",
            0.6, "E-ALERT", "确认卧床姿势与设备位置，必要时重新贴合传感器。",
        ))

    coverage = facts["coverage_overall"]
    if coverage < 0.8:
        sensor_text = "，".join(f"{name} {value:.0%}" for name, value in facts["coverage"].items())
        evidence.append({
            "id": "E-DATA",
            "metric": "coverage",
            "window": None,
            "summary": f"数据覆盖率 {coverage:.0%}（{sensor_text}）",
            "values": {"coverage": round(coverage, 2), "sensors": facts["coverage"]},
        })
        issues.append(_issue(
            "P-06", "数据覆盖不完整", None,
            f"夜间数据覆盖率约 {coverage:.0%}，缺数据的时间段无法判断，结论置信度已相应下调。",
            0.9, "E-DATA", "检查设备供电与网络，保证夜间持续上报。",
        ))

    return issues, evidence


# --------------------------------------------------------------------------
# 规则文案（无模型时的兜底）
# --------------------------------------------------------------------------

def _rule_text(facts: dict, score, issues: list[dict]) -> tuple[str, str]:
    metrics = facts["metrics"]
    temp = metrics["temperature"]
    score_text = f"环境评分 {score} 分" if score is not None else "数据不足，暂不评分"
    if issues:
        headline = issues[0]["title"] + "。" if not issues[0]["title"].endswith("。") else issues[0]["title"]
    elif score is not None and score >= 85:
        headline = "昨晚睡得比较安稳。"
    elif score is not None:
        headline = "昨晚整体平稳。"
    else:
        headline = "这一晚的数据还不够。"

    parts = [
        f"在床 {metrics['in_bed_text']}",
        f"离床 {metrics['out_of_bed_count']} 次",
    ]
    if metrics["motion_segments"]:
        parts.append(f"体动 {metrics['motion_segments']} 段（约 {metrics['motion_per_hour']} 次/小时）")
    if temp["avg"] is not None:
        parts.append(f"室温均值 {temp['avg']:.1f} ℃（{temp['min']:.1f}–{temp['max']:.1f} ℃）")
    if metrics["light_dark_ratio"] is not None:
        parts.append(f"暗环境占比 {metrics['light_dark_ratio']:.0%}")
    narrative = "，".join(parts) + "。" + score_text + "。"
    if facts["partial"]:
        narrative += "本晚尚未结束，数据仍在累积。"
    return headline, narrative


# --------------------------------------------------------------------------
# 大模型
# --------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "你是睡眠环境分析助手，只依据给定的事实 JSON 写中文报告。"
    "严格要求：1) 只能使用 JSON 中已有的数字，不得计算新数字，不得臆造血氧、心率、呼吸、"
    "睡眠分期等项目中不存在的数据；2) 不给出医学诊断，也不评价疾病；"
    "3) 只写结论与概述，问题清单由系统生成，不要重复罗列；"
    '4) 输出必须是 JSON 对象，格式为 {"headline": "一句话结论", "narrative": "150 字以内的概述"}；'
    "5) headline 不超过 20 字，先给判断再给关键依据；narrative 语气克制、具体。"
)


def _extract_json(text: str) -> dict | None:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        match = re.search(r"\{.*\}", text or "", re.S)
        if not match:
            return None
        try:
            return json.loads(match.group(0))
        except ValueError:
            return None


def _collect_numbers(value, acc: set[float]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        acc.add(round(float(value), 1))
        return
    if isinstance(value, str):
        for text in re.findall(r"\d+(?:\.\d+)?", value):
            acc.add(round(float(text), 1))
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _collect_numbers(item, acc)
            if key.endswith("_sec") and isinstance(item, (int, float)):
                hours, rest = divmod(int(item), 3600)
                minutes = rest // 60
                acc.update({float(hours), float(minutes), float(rest // 60)})
        return
    if isinstance(value, list):
        for item in value:
            _collect_numbers(item, acc)


def _text_ok(text, allowed: set[float]) -> bool:
    if not isinstance(text, str) or not text.strip() or len(text) > 800:
        return False
    if any(word in text for word in BANNED_WORDS):
        return False
    for raw in re.findall(r"\d+(?:\.\d+)?", text):
        number = float(raw)
        if number <= 12:  # 小数字（次数、个位数）不敏感
            continue
        if not any(abs(number - item) <= 0.15 for item in allowed):
            return False
    return True


def _model_chain() -> list[str]:
    """主模型 + 备用模型的调用顺序。

    ``GLM_MODEL`` 排最前；``GLM_FALLBACK_MODELS`` 用英文逗号分隔，自动去重。
    付费模型建议放在免费模型之后，这样只有免费模型不可用时才会产生费用。
    """
    primary = (os.getenv("GLM_MODEL") or "glm-4-flash").strip() or "glm-4-flash"
    raw = os.getenv("GLM_FALLBACK_MODELS", ",".join(GLM_FALLBACKS))
    chain: list[str] = []
    for item in [primary, *raw.split(",")]:
        name = item.strip()
        if name and name not in chain:
            chain.append(name)
    return chain


def _call_llm(facts: dict) -> tuple[dict | None, str | None, str | None]:
    """返回 ``(模型输出, 错误, 实际模型名)``。

    按 ``GLM_MODEL`` → 备用模型 的顺序尝试：免费额度对并发和模型白名单都有限制，
    主模型返回 429 时换下一个，全都失败才降级为规则文案。
    """
    key = os.getenv("GLM_API_KEY") or os.getenv("ZHIPU_API_KEY")
    if not key:
        return None, NO_KEY_ERROR, None
    base = os.getenv("GLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4").rstrip("/")
    models = _model_chain()
    payload = {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(facts, ensure_ascii=False)},
        ],
        "temperature": 0.3,
        "response_format": {"type": "json_object"},
    }
    error_text = None
    deadline = monotonic() + LLM_TOTAL_BUDGET_SEC
    for model in models:
        remaining = deadline - monotonic()
        if remaining <= 1:
            error_text = f"备用模型均未在 {LLM_TOTAL_BUDGET_SEC:.0f} 秒内响应"
            break
        try:
            response = httpx.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"model": model, **payload},
                timeout=httpx.Timeout(min(LLM_TIMEOUT_SEC, remaining), connect=5.0),
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
        except Exception as error:  # 网络、鉴权、限流、配额失败都换下一个模型
            logger.warning("报告模型 %s 调用失败: %s", model, error)
            error_text = f"{model}: {type(error).__name__}: {error}"[:200]
            continue
        data = _extract_json(content)
        if isinstance(data, dict):
            return data, None, model
        error_text = f"{model}: 模型返回不是 JSON"
    return None, error_text, None


def _apply_llm(text: dict, facts: dict) -> tuple[str | None, str | None]:
    """校验模型文案：出现事实里没有的数字或臆造指标就整段作废。

    问题清单不交给模型改写——模型容易把标题与证据错配，编号与标题必须稳定可追溯。
    """
    allowed: set[float] = set()
    _collect_numbers(facts, allowed)
    headline = text.get("headline")
    narrative = text.get("narrative")
    headline = headline if _text_ok(headline, allowed) else None
    narrative = narrative if _text_ok(narrative, allowed) else None
    return headline, narrative


# --------------------------------------------------------------------------
# 组装
# --------------------------------------------------------------------------

def build_report(device_id: str, report_date: Date, env_device_id: str | None = None,
                 now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    facts = _collect_facts(device_id, report_date, env_device_id, now)
    score, breakdown = _score(facts)
    issues, evidence = _issues(facts, score)

    metrics = dict(facts["metrics"])
    metrics["score"] = score
    metrics["score_breakdown"] = breakdown

    headline, narrative = _rule_text(facts, score, issues)
    generated_by, model, ai_error = "rules", "rules", None

    payload = {
        "report_date": report_date.isoformat(),
        "night_index": facts["nights"],
        "window": facts["window"],
        "partial": facts["partial"],
        "device_id": device_id,
        "bed_group": facts["group"],
        "env_device_id": facts["env_device"],
        "data_quality": {
            "coverage": round(facts["coverage_overall"], 2),
            "sensors": facts["coverage"],
            "level": (
                "insufficient" if facts["coverage_overall"] < MIN_COVERAGE
                else "low" if facts["coverage_overall"] < 0.8 else "ok"
            ),
        },
        "metrics": metrics,
        "baseline": facts["baseline"],
        "compare": facts["compare"],
        "correlation": {
            "temperature_motion": facts["bucket"]["temperature_motion"],
            "light_motion": facts["bucket"]["light_motion"],
        },
    }

    if facts["hot_points"]:
        # 以本地时钟文本提供给模型，避免它自己换算并写出事实里没有的时间
        tz = _local_tz()
        payload["hot_window"] = {
            "start": min(facts["hot_points"]).astimezone(tz).strftime("%H:%M"),
            "end": max(facts["hot_points"]).astimezone(tz).strftime("%H:%M"),
        }

    text, error, used_model = _call_llm(payload)
    if text:
        ai_headline, ai_narrative = _apply_llm(text, payload)
        if ai_headline or ai_narrative:
            headline = ai_headline or headline
            narrative = ai_narrative or narrative
            generated_by, model = "ai", used_model
        else:
            ai_error = "模型文案未通过校验（出现未提供的数据或臆造指标）"
    else:
        ai_error = error

    payload.update({
        "score": score,
        "headline": headline,
        "narrative": narrative,
        "issues": issues,
        "evidence": evidence,
        "generated_by": generated_by,
        "model": model,
        "ai_error": ai_error,
    })
    return payload


def build_analysis(device_id: str, report_date: Date, env_device_id: str | None = None,
                   now: datetime | None = None) -> dict:
    """只做统计与归因，不调用大模型。

    趋势页需要跨夜基线、相关性与问题清单，但不希望为了看一张卡片去消耗模型额度，
    因此复用与夜间报告完全相同的事实计算，仅跳过文案生成。
    """
    now = now or datetime.now(timezone.utc)
    facts = _collect_facts(device_id, report_date, env_device_id, now)
    score, _ = _score(facts)
    issues, _ = _issues(facts, score)

    payload = {
        "report_date": report_date.isoformat(),
        "night_index": facts["nights"],
        "window": facts["window"],
        "partial": facts["partial"],
        "device_id": device_id,
        "bed_group": facts["group"],
        "env_device_id": facts["env_device"],
        "data_quality": {
            "coverage": round(facts["coverage_overall"], 2),
            "sensors": facts["coverage"],
            "level": (
                "insufficient" if facts["coverage_overall"] < MIN_COVERAGE
                else "low" if facts["coverage_overall"] < 0.8 else "ok"
            ),
        },
        "score": score,
        "metrics": facts["metrics"],
        "baseline": facts["baseline"],
        "compare": facts["compare"],
        "correlation": {
            "temperature_motion": facts["bucket"]["temperature_motion"],
            "light_motion": facts["bucket"]["light_motion"],
        },
        "issues": issues,
    }
    if facts["hot_points"]:
        tz = _local_tz()
        payload["hot_window"] = {
            "start": min(facts["hot_points"]).astimezone(tz).strftime("%H:%M"),
            "end": max(facts["hot_points"]).astimezone(tz).strftime("%H:%M"),
        }
    return payload


def _cache_stale(payload: dict, created_at: str, env_device_id: str | None) -> bool:
    """缓存是否作废重算。

    三种情况必须重算：未结束的夜晚（``partial``）、请求显式指定了另一台环境设备、
    以及模型调用失败降级出的规则文案缓存超过 :data:`RULES_CACHE_TTL_SEC`。
    """
    if payload.get("partial"):
        return True
    if env_device_id is not None and payload.get("env_device_id") != env_device_id:
        return True
    if payload.get("generated_by") != "ai" and payload.get("ai_error") != NO_KEY_ERROR:
        created = _parse(created_at)
        if created is None:
            return True
        if (datetime.now(timezone.utc) - created).total_seconds() > RULES_CACHE_TTL_SEC:
            return True
    return False


def generate_report(device_id: str, report_date: Date, env_device_id: str | None = None,
                    refresh: bool = False) -> dict:
    """优先返回缓存；``refresh=True`` 时重新计算并覆盖。"""
    if not refresh:
        cached = storage.get_report(device_id, report_date.isoformat())
        if cached and not _cache_stale(cached["payload"], cached["created_at"], env_device_id):
            data = dict(cached["payload"])
            data["cached"] = True
            data["generated_at"] = cached["created_at"]
            return data

    data = build_report(device_id, report_date, env_device_id)
    # 未结束的夜晚不落库，否则第二天早上再查拿到的还是半截数据
    if not data["partial"]:
        storage.save_report(
            device_id, report_date.isoformat(), data, data.get("model") or "rules"
        )
    data["cached"] = False
    data["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return data