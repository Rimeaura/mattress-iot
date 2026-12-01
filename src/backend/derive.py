"""把床体原始读数加工成 bed_event 区间。

加工规则（rule_version = v1）：
- BED_SESSION：按 bed_state 生成稳定状态区间。进入在床需持续 5 s，离床需持续
  10 s，在床内状态切换需持续 5 s；超过 60 s 无数据视为断档，区间在最后一个
  采样点截止，避免把离线时间算成在床。
- MOTION_SEGMENT：motion_state=MOVING 的相邻采样，间隔 ≤5 s 合并为一次体动，
  记录起止、时长、峰值和采样条数。
- ALERT：alert_type 非 NONE，或压力板 sensor_status 非 OK，相同原因间隔 ≤10 s
  合并为一段告警。

最近一段区间在数据仍然新鲜时以 end_time=NULL 表示"进行中"。
本模块只依赖原始两表，derived 结果可随时全量重建。
"""

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from backend import storage

logger = logging.getLogger("iot.derive")

RULE_VERSION = "v1"

ENTER_BED_SEC = 5
EXIT_BED_SEC = 10
STATE_CHANGE_SEC = 5
MOTION_MERGE_GAP_SEC = 5
ALERT_MERGE_GAP_SEC = 10
MAX_GAP_SEC = 60

DERIVE_INTERVAL_SEC = int(os.getenv("DERIVE_INTERVAL_SEC", "15"))

_thread: threading.Thread | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds")


def _row_ts(row: dict) -> datetime | None:
    return _parse_ts(row.get("event_time") or row.get("received_at"))


def _ordered(rows: list[dict]) -> list[dict]:
    """按真实时间排序；event_time 可能带不同时区，不能直接按字符串比较。"""
    fallback = datetime.min.replace(tzinfo=timezone.utc)

    def key(row: dict):
        return (_row_ts(row) or fallback, row.get("id") or 0)

    return sorted(rows, key=key)


def _session_event(start, end, state, last_seen=None) -> dict:
    reference = end or last_seen or start
    return {
        "kind": "BED_SESSION",
        "start_time": _iso(start),
        "end_time": _iso(end) if end else None,
        "duration_sec": max(0, int((reference - start).total_seconds())),
        "state": state,
        "rule_version": RULE_VERSION,
    }


def _motion_event(current, end=None, last_seen=None) -> dict:
    reference = end or last_seen or current["end"] or current["start"]
    return {
        "kind": "MOTION_SEGMENT",
        "start_time": _iso(current["start"]),
        "end_time": _iso(end) if end else None,
        "duration_sec": max(0, int((reference - current["start"]).total_seconds())),
        "peak_mg": current["peak"],
        "event_count": current["count"],
        "rule_version": RULE_VERSION,
    }


def _alert_event(current, end=None, last_seen=None) -> dict:
    reference = end or last_seen or current["end"] or current["start"]
    return {
        "kind": "ALERT",
        "start_time": _iso(current["start"]),
        "end_time": _iso(end) if end else None,
        "duration_sec": max(0, int((reference - current["start"]).total_seconds())),
        "reason": current["reason"],
        "rule_version": RULE_VERSION,
    }


def _bed_sessions(rows: list[dict]) -> list[dict]:
    events: list[dict] = []
    stable = None
    candidate = None
    candidate_since = None
    current = None
    last_ts = None

    for row in rows:
        state = (row.get("bed_state") or "").strip().upper()
        if not state:
            continue
        ts = _row_ts(row)
        if ts is None:
            continue

        if last_ts is not None and (ts - last_ts).total_seconds() > MAX_GAP_SEC:
            if current is not None:
                events.append(_session_event(current["start"], last_ts, current["state"]))
            stable = candidate = current = None
            candidate_since = None

        if stable is None:
            stable = state
            current = {"start": ts, "state": state}
        elif state == stable:
            candidate = candidate_since = None
        else:
            if candidate != state:
                candidate = state
                candidate_since = ts
            if state == "OUT_BED":
                required = EXIT_BED_SEC
            elif stable == "OUT_BED":
                required = ENTER_BED_SEC
            else:
                required = STATE_CHANGE_SEC
            if (ts - candidate_since).total_seconds() >= required:
                if current is not None:
                    events.append(_session_event(current["start"], candidate_since, current["state"]))
                stable = state
                current = {"start": candidate_since, "state": state}
                candidate = candidate_since = None

        last_ts = ts

    if current is not None and last_ts is not None:
        if (_now() - last_ts).total_seconds() <= MAX_GAP_SEC:
            events.append(_session_event(current["start"], None, current["state"], last_seen=last_ts))
        else:
            events.append(_session_event(current["start"], last_ts, current["state"]))
    return events


def _motion_segments(rows: list[dict]) -> list[dict]:
    events: list[dict] = []
    current = None
    last_moving = None
    last_ts = None

    for row in rows:
        motion = (row.get("motion_state") or "").strip().upper()
        if not motion:
            continue
        ts = _row_ts(row)
        if ts is None:
            continue

        if last_ts is not None and (ts - last_ts).total_seconds() > MAX_GAP_SEC:
            if current is not None:
                events.append(_motion_event(current, last_moving or current["end"]))
            current = last_moving = None

        if motion == "MOVING":
            peak = row.get("motion_peak_mg")
            peak = int(peak) if peak is not None else 0
            if (
                current is not None
                and last_moving is not None
                and (ts - last_moving).total_seconds() <= MOTION_MERGE_GAP_SEC
            ):
                current["end"] = ts
                current["count"] += 1
                current["peak"] = max(current["peak"], peak)
            else:
                if current is not None:
                    events.append(_motion_event(current, last_moving or current["end"]))
                current = {"start": ts, "end": ts, "peak": peak, "count": 1}
            last_moving = ts
        else:
            if current is not None:
                events.append(_motion_event(current, last_moving or current["end"]))
            current = last_moving = None
        last_ts = ts

    if current is not None:
        if last_moving is not None and (_now() - last_moving).total_seconds() <= MAX_GAP_SEC:
            events.append(_motion_event(current, None, last_seen=last_moving))
        else:
            events.append(_motion_event(current, last_moving or current["end"]))
    return events


def _alerts(rows: list[dict]) -> list[dict]:
    events: list[dict] = []
    current = None
    last_ts = None

    for row in rows:
        # 只处理压力板的帧，避免加速度板的空 alert 字段把告警区间切断
        if not (row.get("bed_state") or "").strip():
            continue
        alert = (row.get("alert_type") or "").strip().upper()
        sensor = (row.get("sensor_status") or "").strip().upper()
        if alert and alert != "NONE":
            reason = alert
        elif sensor and sensor != "OK":
            reason = "SENSOR_FAULT"
        else:
            reason = None

        ts = _row_ts(row)
        if ts is None:
            continue

        if last_ts is not None and (ts - last_ts).total_seconds() > MAX_GAP_SEC:
            if current is not None:
                events.append(_alert_event(current, current["end"]))
            current = None

        if reason is None:
            if current is not None:
                events.append(_alert_event(current, current["end"]))
                current = None
        elif (
            current is not None
            and current["reason"] == reason
            and (ts - current["end"]).total_seconds() <= ALERT_MERGE_GAP_SEC
        ):
            current["end"] = ts
        else:
            if current is not None:
                events.append(_alert_event(current, current["end"]))
            current = {"start": ts, "end": ts, "reason": reason}

        last_ts = ts

    if current is not None:
        if (_now() - current["end"]).total_seconds() <= MAX_GAP_SEC:
            events.append(_alert_event(current, None, last_seen=current["end"]))
        else:
            events.append(_alert_event(current, current["end"]))
    return events


def build_events(rows: list[dict]) -> list[dict]:
    """从原始床体读数生成全部派生区间。"""
    ordered = _ordered(rows)
    events = _bed_sessions(ordered)
    events += _motion_segments(ordered)
    events += _alerts(ordered)
    return events


def pending_transition(device_id: str, confirmed_state: str | None) -> dict | None:
    """实时判断尚未成型的候选状态。

    只读原始读数与已确认区间，不写库。最新原始状态与已确认状态不一致时，
    返回这段候选的起点、已持续秒数、门槛和预计确认时刻。
    """
    if not confirmed_state:
        return None

    rows = storage.fetch_recent_bed_rows(device_id, seconds=MAX_GAP_SEC)
    ordered = _ordered(rows)
    if not ordered:
        return None

    last_ts = _row_ts(ordered[-1])
    if last_ts is None or (_now() - last_ts).total_seconds() > MAX_GAP_SEC:
        return None

    tail_state = (ordered[-1].get("bed_state") or "").strip().upper()
    confirmed = confirmed_state.strip().upper()
    if not tail_state or tail_state == confirmed:
        return None

    # 从末尾往前找到当前这段连续候选状态的第一帧
    index = len(ordered) - 1
    while index > 0:
        previous = (ordered[index - 1].get("bed_state") or "").strip().upper()
        if previous != tail_state:
            break
        index -= 1

    since = _row_ts(ordered[index])
    if since is None:
        return None

    if tail_state == "OUT_BED":
        required = EXIT_BED_SEC
    elif confirmed == "OUT_BED":
        required = ENTER_BED_SEC
    else:
        required = STATE_CHANGE_SEC

    elapsed = max(0, int((_now() - since).total_seconds()))
    return {
        "state": tail_state,
        "since": _iso(since),
        "elapsed_sec": elapsed,
        "required_sec": required,
        "confirm_at": _iso(since + timedelta(seconds=required)),
    }


def derive_device(device_id: str, rows: list[dict] | None = None) -> int:
    """重算单个设备的全部派生区间，返回区间条数。"""
    if rows is None:
        rows = storage.fetch_bed_rows(device_id)
    events = build_events(rows)
    last_id = max((row.get("id") or 0 for row in rows), default=0)
    storage.replace_bed_events(device_id, events, last_id)
    return len(events)


def derive_all(force: bool = False) -> int:
    """只加工有新数据的设备；force=True 时全部重算。"""
    total = 0
    for device_id, max_id in storage.bed_device_watermarks():
        if not force and max_id <= storage.get_derived_watermark(device_id):
            continue
        count = derive_device(device_id)
        logger.info("设备 %s 派生 %d 条区间（原始最大 id=%d）", device_id, count, max_id)
        total += count
    total += close_stale_events()
    return total


# 区间类型与其依赖的原始标记列
_SOURCE_MARKER = {
    "BED_SESSION": "bed_state",
    "ALERT": "bed_state",
    "MOTION_SEGMENT": "motion_state",
}


def close_stale_events() -> int:
    """把设备静默后仍处于进行中的区间收口到最后一帧。

    派生只在有新数据时触发。设备掉线后最后一个区间会一直保持
    ``end_time = NULL``，接口按当前时间累加就会显示成“离床 N 小时”。
    这里每轮兜底：最新原始帧距今超过 ``MAX_GAP_SEC`` 就关闭该区间。
    """
    now = _now()
    cache: dict[tuple[str, str], datetime | None] = {}
    closed = 0
    for event in storage.fetch_open_events():
        marker = _SOURCE_MARKER.get(event["kind"])
        if marker is None:
            continue
        key = (event["device_id"], marker)
        if key not in cache:
            cache[key] = storage.last_raw_ts(event["device_id"], marker)
        last_ts = cache[key]
        if last_ts is None or (now - last_ts).total_seconds() <= MAX_GAP_SEC:
            continue
        started = _parse_ts(event["start_time"])
        if started is None:
            continue
        end = last_ts if last_ts > started else started
        storage.close_bed_event(
            event["id"], _iso(end), max(0, int((end - started).total_seconds()))
        )
        closed += 1
    if closed:
        logger.info("设备静默，收口 %d 条未结束区间", closed)
    return closed


def _run_forever() -> None:
    while True:
        try:
            derive_all()
        except Exception:
            logger.exception("床体派生失败")
        time.sleep(DERIVE_INTERVAL_SEC)


def start_deriver() -> None:
    """启动后台派生线程；重复调用不会创建第二个线程。"""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _thread = threading.Thread(target=_run_forever, name="bed-derive", daemon=True)
    _thread.start()
    logger.info("床体派生线程已启动，间隔 %s 秒", DERIVE_INTERVAL_SEC)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    print("派生区间条数:", derive_all(force=True))
