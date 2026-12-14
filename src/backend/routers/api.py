"""前端查询接口 /api/v1/*（FR-11）。

统一响应体：``{"code": 0, "message": "ok", "data": ...}``；
出错时 ``code`` 取 HTTP 状态码（400/404/500），``data`` 为 null。
"""

import logging
from datetime import date as Date
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from backend import report, storage
from backend.derive import pending_transition

logger = logging.getLogger("iot.api")

router = APIRouter(prefix="/api/v1", tags=["api"])

# NFR-02：超过 2 个上报周期（环境 ≤ 30 s）无数据即判离线
ONLINE_TIMEOUT_SECONDS = 60

# 对外暴露的字段白名单：内部列（自增 id 等）不返回，字段集合保持稳定
ENV_FIELDS = (
    "device_id",
    "temperature",
    "humidity",
    "light",
    "env_status",
    "fan_status",
    "event_time",
    "received_at",
)
BED_FIELDS = (
    "device_id",
    "bed_state",
    "load_presence",
    "confidence",
    "last_event",
    "alert_type",
    "sensor_status",
    "head_shoulder_raw",
    "head_shoulder_net",
    "waist_hip_raw",
    "waist_hip_net",
    "total_net_pressure",
    "waist_hip_ratio",
    "last_event_sec",
    "run_sec",
    "accel_x",
    "accel_y",
    "accel_z",
    "motion_peak_mg",
    "motion_state",
    "motion_count_10s",
    "event_time",
    "received_at",
)
SESSION_FIELDS = ("device_id", "start_time", "end_time", "duration_sec", "state")
MOTION_FIELDS = (
    "device_id",
    "start_time",
    "end_time",
    "duration_sec",
    "peak_mg",
    "event_count",
)
ALERT_FIELDS = ("device_id", "start_time", "end_time", "duration_sec", "reason")
EVENT_FIELDS = (
    "device_id",
    "motion_state",
    "motion_count_10s",
    "motion_peak_mg",
    "event_time",
    "received_at",
)

# BF-10 环境适宜度阈值；上限 27 ℃ 与 BF-11 的开风扇阈值衔接
TEMP_RANGE = (18.0, 26.0)
TEMP_HOT = 27.0
HUMIDITY_RANGE = (40.0, 60.0)
LIGHT_DARK_MAX = 10.0

# 环境节点约定：读取失败/超范围/跳变的通道填占位值，不代表真实读数
ENV_TEMP_SENTINEL = -900.0   # 文档约定 -999.0，留余量避免浮点误差
ENV_STATUS_TEXT = {0: "正常", 1: "读取失败", 2: "超范围", 3: "跳变", 4: "传感器断线"}
# 2/3 是“环境数据异常”，1/4 是“传感器故障”，展示语义不同
ENV_STATUS_HEALTH = {
    0: "ok",
    1: "sensor_fault",
    2: "env_abnormal",
    3: "env_abnormal",
    4: "sensor_fault",
}
ENV_CHANNEL_SENSOR = {
    "temperature": "SHT30（温湿度）",
    "humidity": "SHT30（温湿度）",
    "light": "BH1750（光照）",
}

# 方案 A：只把固件已上报的告警码翻译成文案，后端不重新判定阈值
ALERT_TIPS = {
    "SENSOR_FAULT": ("bad", "传感器故障", "固件报告压力板传感器异常，请检查接线与供电"),
}

# 质量统计要遍历窗口内的逐帧时间戳，限制上限避免大窗口把整表读进内存
QUALITY_MAX_WINDOW_DAYS = 7


def _ok(data) -> dict:
    return {"code": 0, "message": "ok", "data": data}


def _pick(record: Optional[dict], fields: tuple[str, ...]) -> Optional[dict]:
    """按白名单裁剪字段，避免内部列与多余列泄漏到接口。"""
    if record is None:
        return None
    return {field: record.get(field) for field in fields}


def _last_event_at(*records: Optional[dict]) -> Optional[str]:
    """取多条记录中设备侧最晚的事件时间；缺失时回退到后端接收时间。"""
    latest_value = None
    latest_ts = None
    for record in records:
        if not record:
            continue
        value = record.get("event_time") or record.get("received_at")
        if not value:
            continue
        try:
            parsed = _parse_ts(value)
        except ValueError:
            continue
        if latest_ts is None or parsed > latest_ts:
            latest_value, latest_ts = value, parsed
    return latest_value


def _parse_ts(value: str) -> datetime:
    """解析 ISO 8601 时间文本，统一转成 UTC 时区。

    不带时区的时间按**本地时区**理解，与 `/bed/daily` 的 `date` 参数保持一致。
    """
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(timezone.utc)


def _to_query_ts(value: str) -> str:
    """把查询参数归一成 UTC + 毫秒，与库内存储格式一致，便于按字符串比较。"""
    return _parse_ts(value).isoformat(timespec="milliseconds")


def _is_online(last_event_at: Optional[str]) -> bool:
    """设备是否在线。

    用设备侧事件时间判断，而不是后端接收时间：断线期间积压的消息在恢复后
    会集中写入，接收时间很新但设备实际早已停止上报。
    """
    if not last_event_at:
        return False
    try:
        last_event = _parse_ts(last_event_at)
    except ValueError:
        logger.warning("无法解析上报时间: %r", last_event_at)
        return False
    return (datetime.now(timezone.utc) - last_event).total_seconds() <= ONLINE_TIMEOUT_SECONDS


def _normalized_range(
    start: Optional[str], end: Optional[str]
) -> tuple[Optional[str], Optional[str]]:
    """校验时间范围并归一成 UTC ISO 8601，供 SQL 直接比较。"""
    parsed: dict[str, datetime] = {}
    for name, value in (("start", start), ("end", end)):
        if value is None:
            continue
        try:
            parsed[name] = _parse_ts(value)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{name} 不是合法的 ISO 8601 时间: {value}")
    if len(parsed) == 2 and parsed["start"] > parsed["end"]:
        raise HTTPException(status_code=400, detail="start 不能晚于 end")
    return (
        parsed["start"].isoformat(timespec="milliseconds") if "start" in parsed else None,
        parsed["end"].isoformat(timespec="milliseconds") if "end" in parsed else None,
    )


def _ensure_device(device_id: str) -> None:
    """设备从未上报过时统一返回 404，避免前端把“无数据”当成“全 0”。"""
    if not storage.device_exists(device_id):
        raise HTTPException(status_code=404, detail=f"设备 {device_id} 不存在或从未上报")


def _comfort_item(key, label, value, unit, status, text, ideal) -> dict:
    return {
        "key": key,
        "label": label,
        "value": value,
        "unit": unit,
        "status": status,
        "text": text,
        "ideal": ideal,
    }


def _env_values(record: dict) -> tuple[dict, list[str]]:
    """把占位值替换为 None，并返回不可用的通道名。

    占位值来自设备端异常处理：温度/湿度 `-999.0`、光照 `-1`。
    原始值仍保留在数据库中，只在展示与判定时剔除。
    """
    values: dict = {}
    invalid: list[str] = []
    for key in ("temperature", "humidity"):
        value = record.get(key)
        if value is not None and value <= ENV_TEMP_SENTINEL:
            values[key] = None
            invalid.append(key)
        else:
            values[key] = value
    light = record.get("light")
    if light is not None and light < 0:
        values["light"] = None
        invalid.append("light")
    else:
        values["light"] = light
    return values, invalid


def _judge_temperature(value, invalid: bool = False) -> dict:
    low, high = TEMP_RANGE
    ideal = f"{low:g}–{high:g} ℃"
    if invalid:
        return _comfort_item("temperature", "室温", None, "℃", "invalid", "读取异常", ideal)
    if value is None:
        return _comfort_item("temperature", "室温", None, "℃", "unknown", "未上报", ideal)
    if value < low:
        return _comfort_item("temperature", "室温", value, "℃", "warn", "偏冷", ideal)
    if value <= high:
        return _comfort_item("temperature", "室温", value, "℃", "good", "适宜", ideal)
    if value <= TEMP_HOT:
        return _comfort_item("temperature", "室温", value, "℃", "warn", "略热", ideal)
    return _comfort_item("temperature", "室温", value, "℃", "bad", "偏热", ideal)


def _judge_humidity(value, invalid: bool = False) -> dict:
    low, high = HUMIDITY_RANGE
    ideal = f"{low:g}–{high:g} %RH"
    if invalid:
        return _comfort_item("humidity", "湿度", None, "%RH", "invalid", "读取异常", ideal)
    if value is None:
        return _comfort_item("humidity", "湿度", None, "%RH", "unknown", "未上报", ideal)
    if value < low:
        return _comfort_item("humidity", "湿度", value, "%RH", "warn", "偏干", ideal)
    if value > high:
        return _comfort_item("humidity", "湿度", value, "%RH", "warn", "偏湿", ideal)
    return _comfort_item("humidity", "湿度", value, "%RH", "good", "适宜", ideal)


def _judge_light(value, invalid: bool = False) -> dict:
    ideal = f"≤{LIGHT_DARK_MAX:g} lux"
    if invalid:
        return _comfort_item("light", "光照", None, "lux", "invalid", "读取异常", ideal)
    if value is None:
        return _comfort_item("light", "光照", None, "lux", "unknown", "未上报", ideal)
    if value <= LIGHT_DARK_MAX:
        return _comfort_item("light", "光照", value, "lux", "good", "暗，利于入睡", ideal)
    return _comfort_item("light", "光照", value, "lux", "warn", "偏亮", ideal)


def _comfort(record: Optional[dict]) -> dict:
    """BF-10 环境适宜度：逐项判定 + 一句结论，并区分数据异常与传感器故障。"""
    if record is None:
        items = [_judge_temperature(None), _judge_humidity(None), _judge_light(None)]
        return {
            "level": "unknown",
            "health": "unknown",
            "status": None,
            "status_text": "无数据",
            "affected_sensors": [],
            "summary": "数据不足，无法判定",
            "items": items,
            "issues": [],
            "unavailable": [],
        }

    values, invalid = _env_values(record)
    status = record.get("env_status")
    health = ENV_STATUS_HEALTH.get(status, "unknown")
    if status is None and invalid:
        # 状态码缺失但出现占位值，无法区分异常类型
        health = "unknown"

    items = [
        _judge_temperature(values["temperature"], "temperature" in invalid),
        _judge_humidity(values["humidity"], "humidity" in invalid),
        _judge_light(values["light"], "light" in invalid),
    ]
    issues = [
        f"{item['label']} {item['value']:g} {item['unit']} {item['text']}（建议 {item['ideal']}）"
        for item in items
        if item["status"] in ("warn", "bad")
    ]
    unavailable = [item["label"] for item in items if item["status"] == "invalid"]

    sensors: list[str] = []
    for channel in invalid:
        name = ENV_CHANNEL_SENSOR[channel]
        if name not in sensors:
            sensors.append(name)

    statuses = {item["status"] for item in items}
    if "bad" in statuses:
        base_level = "bad"
    elif "warn" in statuses:
        base_level = "warn"
    elif "good" in statuses:
        base_level = "good"
    else:
        base_level = "unknown"

    status_text = ENV_STATUS_TEXT.get(status, "未提供")
    if health == "sensor_fault":
        level = "bad"
        summary = f"传感器故障：{'、'.join(sensors) or '数据源'}不可用（{status_text}），本帧数据不可信"
    elif health == "env_abnormal":
        level = "bad" if base_level == "bad" else "warn"
        summary = f"环境数据异常：{'、'.join(sensors) or '部分通道'}读数异常（{status_text}），本帧数据不可信"
        if issues:
            summary += "；" + "、".join(issues)
    elif base_level == "bad":
        level = "bad"
        summary = "现在不建议就睡：" + "、".join(issues)
    elif base_level == "warn":
        level = "warn"
        summary = "基本可以睡，但" + "、".join(issues)
    elif base_level == "good":
        level = "good"
        summary = "现在可以睡"
    else:
        level = "unknown"
        summary = "数据不足，无法判定"

    return {
        "level": level,
        "health": health,
        "status": status,
        "status_text": status_text,
        "affected_sensors": sensors,
        "summary": summary,
        "items": items,
        "issues": issues,
        "unavailable": unavailable,
    }


def _range_or_last_day(
    start: Optional[str], end: Optional[str]
) -> tuple[str, str]:
    """缺省取最近 24 小时，避免整库扫描。"""
    if start or end:
        start, end = _normalized_range(start, end)
        now = datetime.now(timezone.utc)
        return (
            start or (now - timedelta(days=1)).isoformat(timespec="milliseconds"),
            end or now.isoformat(timespec="milliseconds"),
        )
    now = datetime.now(timezone.utc)
    return (
        (now - timedelta(days=1)).isoformat(timespec="milliseconds"),
        now.isoformat(timespec="milliseconds"),
    )


def _duration_sec(start_time: str, end_time: Optional[str]) -> int:
    begun = _parse_ts(start_time)
    finished = _parse_ts(end_time) if end_time else datetime.now(timezone.utc)
    return max(0, int((finished - begun).total_seconds()))


def _downsample(rows: list[dict], points: int) -> list[dict]:
    """把历史点按数量分桶求均值，桶内时间取第一个点（降采样）。"""
    if len(rows) <= points:
        return rows
    result = []
    total = len(rows)
    for index in range(points):
        bucket = rows[index * total // points : (index + 1) * total // points]
        values = [row["value"] for row in bucket if row["value"] is not None]
        result.append(
            {
                "time": bucket[0]["time"],
                "value": sum(values) / len(values) if values else None,
            }
        )
    return result


@router.get("/devices")
def list_devices():
    """设备列表与在线状态。"""
    devices = []
    for item in storage.query_devices():
        if item["has_env"] and item["has_bed"]:
            device_type = "combined"
        elif item["has_env"]:
            device_type = "env"
        else:
            device_type = "bed"
        devices.append(
            {
                "device_id": item["device_id"],
                "device_type": device_type,
                "online": _is_online(item["last_event_at"]),
                "last_event_at": item["last_event_at"],
                "last_received_at": item["last_received_at"],
            }
        )
    return _ok(devices)


@router.get("/devices/{device_id}/latest")
def latest_data(device_id: str):
    """设备最新一条环境数据与卧床数据。"""
    env = storage.query_latest(device_id, "env_readings")
    bed = storage.query_latest(device_id, "bed_monitor_readings")
    if env is None and bed is None:
        raise HTTPException(status_code=404, detail=f"设备 {device_id} 无上报数据")
    last_event_at = _last_event_at(env, bed)
    last_received_at = max(
        record["received_at"] for record in (env, bed) if record is not None
    )
    env_assessment = _comfort(env) if env is not None else None
    return _ok(
        {
            "device_id": device_id,
            "online": _is_online(last_event_at),
            "last_event_at": last_event_at,
            "last_received_at": last_received_at,
            "env": _pick(env, ENV_FIELDS),
            # 原始值可能为占位值（-999.0 / -1），前端应按这两个字段判断可用性
            "env_health": env_assessment["health"] if env_assessment else None,
            "env_status_text": env_assessment["status_text"] if env_assessment else None,
            "bed": _pick(bed, BED_FIELDS),
        }
    )

# 支持历史曲线查询（降采样）
@router.get("/devices/{device_id}/history")
def history(
    device_id: str,
    metric: str = Query(..., description="指标名，见 storage.METRICS"),
    start: Optional[str] = Query(None, description="起始时间 ISO 8601"),
    end: Optional[str] = Query(None, description="结束时间 ISO 8601"),
    points: int = Query(200, ge=2, le=1000, description="降采样后的点数上限"),
):
    """历史曲线（降采样）。"""
    spec = storage.METRICS.get(metric)
    if spec is None:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的 metric: {metric}，可选: {', '.join(sorted(storage.METRICS))}",
        )
    table, column, unit = spec
    _ensure_device(device_id)
    start, end = _normalized_range(start, end)
    rows = storage.query_history(device_id, table, column, start, end)
    return _ok(
        {
            "device_id": device_id,
            "metric": metric,
            "unit": unit,
            "count": len(rows),
            "points": _downsample(rows, points),
        }
    )


@router.get("/devices/{device_id}/quality")
def device_quality(
    device_id: str,
    start: Optional[str] = Query(None, description="起始时间 ISO 8601，缺省 24 小时前"),
    end: Optional[str] = Query(None, description="结束时间 ISO 8601，缺省当前"),
):
    """上报质量：完整率、丢帧、补传帧与时钟偏移。"""
    _ensure_device(device_id)
    start, end = _range_or_last_day(start, end)
    span = _parse_ts(end) - _parse_ts(start)
    if span > timedelta(days=QUALITY_MAX_WINDOW_DAYS):
        raise HTTPException(
            status_code=400,
            detail=f"时间范围不能超过 {QUALITY_MAX_WINDOW_DAYS} 天",
        )
    stats = storage.query_quality(device_id, start, end)
    if stats is None:
        raise HTTPException(status_code=404, detail=f"设备 {device_id} 无读数")
    return _ok(
        {
            "device_id": device_id,
            "window": {"start": start, "end": end, "seconds": int(span.total_seconds())},
            **stats,
        }
    )


@router.get("/bed/state")
def bed_state(device_id: Optional[str] = Query(None, description="设备 ID，缺省取最近上报")):
    """床位状态。

    压力板提供 bedState，加速度板提供运动信息。两台设备异步上报，
    这里各取最新一帧原样返回；某一侧没有数据时对应字段为 null。
    """
    pressure = storage.query_latest_bed(device_id, "bed_state")
    accel = storage.query_latest_bed(device_id, "accel_x")
    if pressure is None and accel is None:
        if device_id:
            _ensure_device(device_id)
        raise HTTPException(status_code=404, detail="无床体数据")
    records = [record for record in (pressure, accel) if record is not None]
    last_event_at = _last_event_at(*records)
    last_received_at = max(record["received_at"] for record in records)
    resolved_id = device_id or (pressure["device_id"] if pressure else accel["device_id"])

    pressure_online = _is_online(_last_event_at(pressure))
    accel_online = _is_online(_last_event_at(accel))
    # 床态由压力板给出，在线判定以它为准；没有压力板数据时才退回加速度板
    online = pressure_online if pressure is not None else accel_online

    current_session = None
    session = storage.query_latest_session(resolved_id)
    if session is not None:
        started = _parse_ts(session["start_time"])
        ended = _parse_ts(session["end_time"]) if session["end_time"] else None
        now = datetime.now(timezone.utc)
        if ended is not None:
            if (now - ended).total_seconds() <= ONLINE_TIMEOUT_SECONDS:
                current_session = {
                    "start_time": session["start_time"],
                    "state": session["state"],
                    "duration_sec": max(0, int((ended - started).total_seconds())),
                    "stale": False,
                }
        else:
            # 开放区间：压力板已静默但派生尚未收口时，时长冻结在最后一帧，
            # 不能按当前时间累加，否则会显示成“离床 N 小时”
            if pressure_online:
                reference, stale = now, False
            else:
                reference = _parse_ts(_last_event_at(pressure) or session["start_time"])
                stale = True
            current_session = {
                "start_time": session["start_time"],
                "state": session["state"],
                "duration_sec": max(0, int((reference - started).total_seconds())),
                "stale": stale,
            }

    pending = pending_transition(
        resolved_id, current_session["state"] if current_session else None
    )

    return _ok(
        {
            "device_id": resolved_id,
            "bed_state": pressure["bed_state"] if pressure else None,
            "online": online,
            "pressure_online": pressure_online,
            "accel_online": accel_online,
            "last_event_at": last_event_at,
            "last_received_at": last_received_at,
            "pressure": _pick(pressure, BED_FIELDS),
            "accel": _pick(accel, BED_FIELDS),
            "current_session": current_session,
            "pending": pending,
        }
    )


def _in_bed_seconds(spans: list[tuple[str, Optional[str], Optional[str]]]) -> int:
    """把状态区间折算成在床总秒数，进行中的区间算到当前时刻。

    这是全量聚合，不受 limit 分页影响；``OUT_BED`` 区间不计入。
    """
    now = datetime.now(timezone.utc)
    total = 0.0
    for start_time, end_time, state in spans:
        if (state or "").strip().upper() == "OUT_BED":
            continue
        begun = _parse_ts(start_time)
        finished = _parse_ts(end_time) if end_time else now
        if finished > begun:
            total += (finished - begun).total_seconds()
    return int(total)


@router.get("/bed/sessions")
def bed_sessions(
    device_id: Optional[str] = Query(None, description="设备 ID，缺省查全部设备"),
    start: Optional[str] = Query(None, description="起始时间 ISO 8601"),
    end: Optional[str] = Query(None, description="结束时间 ISO 8601"),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0, description="分页偏移"),
):
    """在床状态区间（由原始 bed_state 加工，已做防抖与断档截断）。"""
    if device_id:
        _ensure_device(device_id)
    start, end = _normalized_range(start, end)
    total, items = storage.query_derived_events(
        device_id, "BED_SESSION", start, end, limit, offset
    )
    now = datetime.now(timezone.utc)
    for item in items:
        if item["end_time"] is None:
            item["duration_sec"] = max(
                0, int((now - _parse_ts(item["start_time"])).total_seconds())
            )
    in_bed_sec = _in_bed_seconds(
        storage.bed_event_spans(device_id, "BED_SESSION", start, end)
    )
    return _ok(
        {
            "total": total,
            "in_bed_sec": in_bed_sec,
            "items": [_pick(item, SESSION_FIELDS) for item in items],
        }
    )


@router.get("/bed/motion/daily")
def bed_motion_daily(
    device_id: Optional[str] = Query(None, description="设备 ID，缺省统计全部床"),
    start: Optional[str] = Query(None, description="起始时间 ISO 8601"),
    end: Optional[str] = Query(None, description="结束时间 ISO 8601"),
):
    """按自然日统计体动次数：一次体动 = 一个连续的 MOVING 片段。"""
    if device_id:
        _ensure_device(device_id)
    start, end = _normalized_range(start, end)
    items = storage.motion_daily_counts(device_id, start, end)
    return _ok({"total": sum(item["count"] for item in items), "items": items})


@router.get("/bed/motion")
def bed_motion(
    device_id: Optional[str] = Query(None, description="设备 ID，缺省查全部设备"),
    start: Optional[str] = Query(None, description="起始时间 ISO 8601"),
    end: Optional[str] = Query(None, description="结束时间 ISO 8601"),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0, description="分页偏移"),
):
    """体动片段（相邻 MOVING 已按 5 秒间隔合并为一次动作）。"""
    if device_id:
        _ensure_device(device_id)
    start, end = _normalized_range(start, end)
    total, items = storage.query_derived_events(
        device_id, "MOTION_SEGMENT", start, end, limit, offset
    )
    now = datetime.now(timezone.utc)
    for item in items:
        if item["end_time"] is None:
            item["duration_sec"] = max(
                0, int((now - _parse_ts(item["start_time"])).total_seconds())
            )
    return _ok(
        {
            "total": total,
            "motion_peak_mg": storage.bed_event_peak_mg(
                device_id, "MOTION_SEGMENT", start, end
            ),
            "items": [_pick(item, MOTION_FIELDS) for item in items],
        }
    )


@router.get("/bed/alerts")
def bed_alerts(
    device_id: Optional[str] = Query(None, description="设备 ID，缺省查全部设备"),
    start: Optional[str] = Query(None, description="起始时间 ISO 8601"),
    end: Optional[str] = Query(None, description="结束时间 ISO 8601"),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0, description="分页偏移"),
):
    """告警区间（相同原因间隔 ≤10 秒已合并为一段）。"""
    if device_id:
        _ensure_device(device_id)
    start, end = _normalized_range(start, end)
    total, items = storage.query_derived_events(
        device_id, "ALERT", start, end, limit, offset
    )
    now = datetime.now(timezone.utc)
    for item in items:
        if item["end_time"] is None:
            item["duration_sec"] = max(
                0, int((now - _parse_ts(item["start_time"])).total_seconds())
            )
    return _ok(
        {
            "total": total,
            "items": [_pick(item, ALERT_FIELDS) for item in items],
        }
    )


@router.get("/bed/daily")
def bed_daily(
    device_id: str = Query(..., description="设备 ID"),
    date: Optional[str] = Query(None, description="自然日 YYYY-MM-DD，缺省今天"),
):
    """按自然日汇总在床时长、离床次数、体动与告警。"""
    local_tz = datetime.now().astimezone().tzinfo
    if date:
        try:
            day = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=local_tz)
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f"date 不是合法的 YYYY-MM-DD: {date}"
            )
    else:
        now = datetime.now(local_tz)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = day + timedelta(days=1)
    _ensure_device(device_id)
    summary = storage.bed_daily_summary(
        device_id,
        day.astimezone(timezone.utc).isoformat(timespec="milliseconds"),
        end.astimezone(timezone.utc).isoformat(timespec="milliseconds"),
    )
    # 回显按本地时区给出的自然日边界，便于前端直接展示
    summary["start"] = day.isoformat()
    summary["end"] = end.isoformat()
    return _ok(summary)


@router.get("/bed/events")
def bed_events(
    device_id: Optional[str] = Query(None, description="设备 ID，缺省查全部设备"),
    start: Optional[str] = Query(None, description="起始时间 ISO 8601"),
    end: Optional[str] = Query(None, description="结束时间 ISO 8601"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0, description="分页偏移"),
):
    """体动事件记录（FR-02）。"""
    if device_id:
        _ensure_device(device_id)
    start, end = _normalized_range(start, end)
    total, items = storage.query_bed_events(device_id, start, end, limit, offset)
    return _ok(
        {
            "total": total,
            "items": [_pick(item, EVENT_FIELDS) for item in items],
        }
    )


# ---------------------------------------------------------------------------
# 看板与时间轴（BF-10 / BF-14 / BF-16 / BF-04 / BF-02）
# ---------------------------------------------------------------------------


@router.get("/env/comfort")
def env_comfort(device_id: str = Query(..., description="环境设备 ID")):
    """环境适宜度判定（BF-10）。"""
    _ensure_device(device_id)
    record = storage.query_latest(device_id, "env_readings")
    if record is None:
        raise HTTPException(status_code=404, detail=f"设备 {device_id} 无环境数据")
    result = _comfort(record)
    result.update(
        {
            "device_id": device_id,
            "fan_status": record.get("fan_status"),
            "online": _is_online(record.get("event_time") or record.get("received_at")),
            "event_time": record.get("event_time"),
            "received_at": record.get("received_at"),
        }
    )
    return _ok(result)


@router.get("/tips")
def realtime_tips(
    device_id: Optional[str] = Query(None, description="床体设备 ID，缺省取最近上报"),
    env_device_id: Optional[str] = Query(None, description="环境设备 ID，缺省取最近上报"),
):
    """实时提示：把设备与环境已上报的状态翻译成可读建议。

    只做文案映射，不在后端重新判定阈值——来源分别是固件的 alert_type /
    sensor_status、环境节点的 env_status，以及 /env/comfort 的同款判定结果。
    """
    tips: list[dict] = []
    seen: set[str] = set()

    def add(level: str, code: str, title: str, detail: str, source: str) -> None:
        if code in seen:
            return
        seen.add(code)
        tips.append(
            {"level": level, "code": code, "title": title, "detail": detail, "source": source}
        )

    bed = (
        storage.query_latest(device_id, "bed_monitor_readings")
        if device_id
        else storage.query_latest_bed(None, "bed_state")
    )
    env = (
        storage.query_latest(env_device_id, "env_readings")
        if env_device_id
        else storage.query_latest_env()
    )

    if bed is not None:
        last = bed.get("event_time") or bed.get("received_at")
        if not _is_online(last):
            add(
                "warn",
                "BED_OFFLINE",
                "床体设备离线",
                f"已超过 {ONLINE_TIMEOUT_SECONDS} 秒没有上报，实时值不可信",
                "device",
            )
        alert = (bed.get("alert_type") or "").strip().upper()
        if alert and alert != "NONE":
            level, title, detail = ALERT_TIPS.get(
                alert, ("warn", f"设备告警：{alert}", "固件上报了告警，请检查床体设备")
            )
            add(level, alert, title, detail, "firmware")
        sensor = (bed.get("sensor_status") or "").strip().upper()
        if sensor and sensor != "OK":
            add(
                "warn",
                "SENSOR_FAULT",
                "传感器故障",
                f"压力板 sensor_status = {sensor}，请检查传感器连接",
                "firmware",
            )

    if env is not None:
        last = env.get("event_time") or env.get("received_at")
        if not _is_online(last):
            add(
                "warn",
                "ENV_OFFLINE",
                "环境节点离线",
                f"已超过 {ONLINE_TIMEOUT_SECONDS} 秒没有上报，请检查网关与环境节点供电",
                "device",
            )
        status = env.get("env_status")
        health = ENV_STATUS_HEALTH.get(status, "unknown")
        status_text = ENV_STATUS_TEXT.get(status, "未提供")
        if health == "sensor_fault":
            add("bad", "ENV_SENSOR_FAULT", "环境传感器故障", f"{status_text}，本帧环境数据不可信", "env")
        elif health == "env_abnormal":
            add("warn", "ENV_ABNORMAL", "环境数据异常", f"{status_text}，请检查环境节点", "env")
        assessment = _comfort(env)
        if assessment["level"] in ("warn", "bad"):
            add(assessment["level"], "COMFORT", "环境建议", assessment["summary"], "env")

    if bed is None and env is None:
        add("unknown", "NO_DATA", "暂无数据", "还没有收到任何设备上报", "system")
    elif not tips:
        add("good", "OK", "当前无异常", "床体与环境均在正常上报", "system")

    return _ok(
        {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tips": tips,
        }
    )


@router.get("/bed/overview")
def bed_overview(
    device_id: Optional[str] = Query(None, description="床体设备 ID，缺省取最近上报"),
    env_device_id: Optional[str] = Query(
        None, description="环境设备 ID，缺省取最近上报的环境设备"
    ),
):
    """首页一屏所需数据（BF-14）：床态与时长、环境与适宜度、在线、当前告警。"""
    pressure = storage.query_latest_bed(device_id, "bed_state")
    accel = storage.query_latest_bed(device_id, "accel_x")
    if pressure is None and accel is None:
        if device_id:
            _ensure_device(device_id)
        raise HTTPException(status_code=404, detail="无床体数据")
    bed_records = [record for record in (pressure, accel) if record is not None]
    resolved_id = device_id or (
        pressure["device_id"] if pressure else accel["device_id"]
    )

    session = storage.query_latest_session(resolved_id)
    pressure_online = _is_online(_last_event_at(pressure))
    accel_online = _is_online(_last_event_at(accel))
    bed = {
        "state": pressure["bed_state"] if pressure else None,
        "confirmed_state": None,
        "start_time": None,
        "duration_sec": None,
        "stale": False,
    }
    if session is not None:
        started = _parse_ts(session["start_time"])
        ended = _parse_ts(session["end_time"]) if session["end_time"] else None
        now = datetime.now(timezone.utc)
        if ended is not None:
            if (now - ended).total_seconds() <= ONLINE_TIMEOUT_SECONDS:
                bed.update(
                    {
                        "confirmed_state": session["state"],
                        "start_time": session["start_time"],
                        "duration_sec": max(0, int((ended - started).total_seconds())),
                    }
                )
        elif pressure_online:
            bed.update(
                {
                    "confirmed_state": session["state"],
                    "start_time": session["start_time"],
                    "duration_sec": max(0, int((now - started).total_seconds())),
                }
            )
        else:
            # 压力板已静默：冻结在最后一帧，避免“离床 N 小时”的假时长
            reference = _parse_ts(_last_event_at(pressure) or session["start_time"])
            bed.update(
                {
                    "confirmed_state": session["state"],
                    "start_time": session["start_time"],
                    "duration_sec": max(0, int((reference - started).total_seconds())),
                    "stale": True,
                }
            )
    bed["pending"] = pending_transition(
        resolved_id, session["state"] if session is not None else None
    )

    alert = None
    _, alert_rows = storage.query_derived_events(resolved_id, "ALERT", None, None, 1)
    if alert_rows:
        row = alert_rows[0]
        now = datetime.now(timezone.utc)
        active = pressure_online and (
            row["end_time"] is None
            or (now - _parse_ts(row["end_time"])).total_seconds() <= ONLINE_TIMEOUT_SECONDS
        )
        alert = {
            "active": active,
            "reason": row["reason"],
            "start_time": row["start_time"],
            "duration_sec": _duration_sec(row["start_time"], None if active else row["end_time"]),
        }

    env_device = env_device_id
    if env_device is None:
        for item in storage.query_devices():
            if item["has_env"]:
                env_device = item["device_id"]
                break
    env = None
    env_record = None
    if env_device:
        env_record = storage.query_latest(env_device, "env_readings")
        if env_record is not None:
            env = {
                "device_id": env_device,
                "temperature": env_record.get("temperature"),
                "humidity": env_record.get("humidity"),
                "light": env_record.get("light"),
                "env_status": env_record.get("env_status"),
                "fan_status": env_record.get("fan_status"),
                "event_time": env_record.get("event_time"),
                "received_at": env_record.get("received_at"),
                "online": _is_online(
                    env_record.get("event_time") or env_record.get("received_at")
                ),
                "comfort": _comfort(env_record),
            }

    records = bed_records + ([env_record] if env else [])
    return _ok(
        {
            "device_id": resolved_id,
            "bed_group": storage.bed_group(resolved_id),
            "bed": bed,
            "env": env,
            "alert": alert,
            "online": pressure_online if pressure is not None else accel_online,
            "pressure_online": pressure_online,
            "accel_online": accel_online,
            "last_event_at": _last_event_at(*bed_records),
            "last_received_at": max(record["received_at"] for record in records),
        }
    )


def _timeline_item(kind: str, row: dict, state: Optional[str] = None) -> dict:
    return {
        "type": kind,
        "time": row["start_time"],
        "end_time": row["end_time"],
        "duration_sec": _duration_sec(row["start_time"], row["end_time"]),
        "device_id": row["device_id"],
        "state": state,
        "peak_mg": row.get("peak_mg"),
        "event_count": row.get("event_count"),
        "reason": row.get("reason"),
    }


@router.get("/bed/timeline")
def bed_timeline(
    device_id: Optional[str] = Query(None, description="床体设备 ID，缺省查全部设备"),
    start: Optional[str] = Query(None, description="起始时间，缺省 24 小时前"),
    end: Optional[str] = Query(None, description="结束时间，缺省当前"),
    limit: int = Query(200, ge=1, le=1000, description="最多返回最近多少条"),
):
    """事件时间轴（BF-16）：上下床、体动片段、告警按时间排成一条线。"""
    if device_id:
        _ensure_device(device_id)
    start, end = _range_or_last_day(start, end)
    group = storage.bed_group(device_id) if device_id else None
    sessions = storage.bed_event_list("BED_SESSION", start, end, group=group)
    motions = storage.bed_event_list("MOTION_SEGMENT", start, end, group=group)
    alerts = storage.bed_event_list("ALERT", start, end, group=group)

    events = [
        _timeline_item(
            "BED_OUT" if (row.get("state") or "").upper() == "OUT_BED" else "BED_IN",
            row,
            state=row.get("state"),
        )
        for row in sessions
    ]
    events += [_timeline_item("MOTION", row) for row in motions]
    events += [_timeline_item("ALERT", row) for row in alerts]
    events.sort(key=lambda item: (item["time"], item["type"]))

    total = len(events)
    if total > limit:
        events = events[-limit:]
    return _ok({"total": total, "start": start, "end": end, "items": events})


@router.get("/bed/out-of-bed")
def bed_out_of_bed(
    device_id: Optional[str] = Query(None, description="床体设备 ID，缺省查全部设备"),
    start: Optional[str] = Query(None, description="起始时间，缺省 24 小时前"),
    end: Optional[str] = Query(None, description="结束时间，缺省当前"),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0, description="分页偏移"),
):
    """离床记录（BF-04）：每次离床的起止时刻与时长，按时间正序。"""
    if device_id:
        _ensure_device(device_id)
    start, end = _range_or_last_day(start, end)
    group = storage.bed_group(device_id) if device_id else None
    # 不传 end 是为了让 23:58 离床、次日 00:05 回床的记录能配对
    sessions = storage.bed_event_list("BED_SESSION", start, None, group=group)

    items = []
    for index, row in enumerate(sessions):
        if (row.get("state") or "").upper() != "OUT_BED":
            continue
        left_at = row["start_time"]
        if left_at > end:
            break
        returned_at = (
            sessions[index + 1]["start_time"] if index + 1 < len(sessions) else None
        )
        items.append(
            {
                "device_id": row["device_id"],
                "left_at": left_at,
                "returned_at": returned_at,
                "duration_sec": _duration_sec(left_at, returned_at),
                "ongoing": returned_at is None,
            }
        )

    total = len(items)
    return _ok({"total": total, "items": items[offset : offset + limit]})


@router.get("/bed/motion/recent")
def bed_motion_recent(
    device_id: Optional[str] = Query(None, description="床体设备 ID，缺省查全部设备"),
    minutes: int = Query(10, ge=1, le=1440, description="回看多少分钟"),
    bucket_sec: int = Query(60, ge=10, le=3600, description="分桶粒度（秒）"),
):
    """近 N 分钟体动分桶（BF-02），可直接用于柱状条。"""
    if device_id:
        _ensure_device(device_id)
    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(minutes=minutes)
    group = storage.bed_group(device_id) if device_id else None
    segments = storage.bed_event_list(
        "MOTION_SEGMENT",
        start_dt.isoformat(timespec="milliseconds"),
        end_dt.isoformat(timespec="milliseconds"),
        group=group,
    )

    base = int(start_dt.timestamp())
    count = int((end_dt.timestamp() - base) // bucket_sec) + 1
    buckets = [
        {
            "time": datetime.fromtimestamp(base + index * bucket_sec, tz=timezone.utc).isoformat(
                timespec="seconds"
            ),
            "count": 0,
            "peak_mg": None,
        }
        for index in range(count)
    ]
    for row in segments:
        index = int((_parse_ts(row["start_time"]).timestamp() - base) // bucket_sec)
        index = min(max(index, 0), count - 1)
        bucket = buckets[index]
        bucket["count"] += 1
        peak = row.get("peak_mg")
        if peak is not None:
            bucket["peak_mg"] = peak if bucket["peak_mg"] is None else max(bucket["peak_mg"], peak)

    return _ok(
        {
            "device_id": device_id,
            "minutes": minutes,
            "bucket_sec": bucket_sec,
            "total_segments": len(segments),
            "per_minute": round(len(segments) / minutes, 2),
            "buckets": buckets,
        }
    )


@router.get("/bed/analysis")
def bed_analysis(
    device_id: str = Query(..., description="床体设备 ID，传压力板或加速度板均可"),
    date: Optional[str] = Query(None, description="报告日期 YYYY-MM-DD（醒来那天），缺省为今天"),
    env_device_id: Optional[str] = Query(None, description="环境设备 ID，缺省自动选择最近上报的一台"),
):
    """跨夜基线、相关性与归因条目：只统计，不调用大模型。"""
    _ensure_device(device_id)
    if date:
        try:
            report_date = Date.fromisoformat(date)
        except ValueError:
            raise HTTPException(status_code=400, detail="date 需为 YYYY-MM-DD")
    else:
        report_date = datetime.now().astimezone().date()
    if report_date > datetime.now().astimezone().date() + timedelta(days=1):
        raise HTTPException(status_code=400, detail="date 不能晚于明天")

    try:
        data = report.build_analysis(device_id, report_date, env_device_id)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error))
    return _ok(data)


@router.get("/bed/report")
def bed_report(
    device_id: str = Query(..., description="床体设备 ID，传压力板或加速度板均可"),
    date: Optional[str] = Query(None, description="报告日期 YYYY-MM-DD（醒来那天），缺省为今天"),
    env_device_id: Optional[str] = Query(None, description="环境设备 ID，缺省自动选择最近上报的一台"),
    refresh: bool = Query(False, description="true 时忽略缓存重新生成"),
):
    """夜间环境报告：指标与问题清单由后端计算，措辞可由大模型生成。

    ``generated_by`` 为 ``ai`` 表示大模型参与撰写，``rules`` 表示使用规则文案。
    无论哪种模式，数字都来自后端计算，模型失败不影响接口可用。
    """
    _ensure_device(device_id)
    if date:
        try:
            report_date = Date.fromisoformat(date)
        except ValueError:
            raise HTTPException(status_code=400, detail="date 需为 YYYY-MM-DD")
    else:
        report_date = datetime.now().astimezone().date()
    if report_date > datetime.now().astimezone().date() + timedelta(days=1):
        # 允许明天：今晚 18:00 之后查“正在进行的那一晚”，此时 partial=true
        raise HTTPException(status_code=400, detail="date 不能晚于明天")

    try:
        data = report.generate_report(device_id, report_date, env_device_id, refresh)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error))

    latest = storage.query_latest_bed(device_id)
    data["online"] = _is_online(_last_event_at(latest)) if latest else False
    return _ok(data)
