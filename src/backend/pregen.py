"""夜间报告预生成：每天固定时刻把前一晚的报告算好并写入缓存。

大模型在白天常被限流或排队，用户点开报告页要等十几秒，甚至降级成规则文案。
这里在每晚结束后的固定时刻（默认 08:10 之后）后台生成一次，白天请求直接命中缓存，
模型当时是否可用就不再影响使用体验。生成失败只记日志，不影响接口可用性。
"""

import logging
import os
import threading
import time
from datetime import datetime

from backend import report, storage

logger = logging.getLogger("iot.pregen")

DEFAULT_HOUR = 8
# 夜间窗口在 08:00 结束，留 10 分钟余量，避免恰好落在 partial 状态而无法缓存
DEFAULT_MINUTE = 10
DEFAULT_INTERVAL_SEC = 300.0

_thread: threading.Thread | None = None


def _pregen_hour() -> int:
    raw = os.getenv("REPORT_PREGEN_HOUR", str(DEFAULT_HOUR)).strip()
    try:
        value = int(raw)
    except ValueError:
        logger.warning("REPORT_PREGEN_HOUR=%r 不是整数，回退 %d 点", raw, DEFAULT_HOUR)
        return DEFAULT_HOUR
    if not 0 <= value <= 23:
        logger.warning("REPORT_PREGEN_HOUR=%d 超出 0–23，回退 %d 点", value, DEFAULT_HOUR)
        return DEFAULT_HOUR
    return value


def _interval_sec() -> float:
    raw = os.getenv("REPORT_PREGEN_INTERVAL_SEC", str(int(DEFAULT_INTERVAL_SEC))).strip()
    try:
        return max(30.0, float(raw))
    except ValueError:
        return DEFAULT_INTERVAL_SEC


def bed_devices() -> list[str]:
    """每张床只取一台设备：报告按设备组计算，两块板会得到同一份结果。"""
    groups: dict[str, str] = {}
    for item in storage.query_devices():
        if not item["has_bed"]:
            continue
        device_id = item["device_id"]
        group = storage.bed_group(device_id) or device_id
        groups.setdefault(group, device_id)
    return list(groups.values())


def run_once(now: datetime | None = None) -> int:
    """为每张床生成“昨晚”的报告；已有缓存直接命中。返回本次新生成的份数。"""
    moment = now or datetime.now().astimezone()
    report_date = moment.date()
    generated = 0
    for device_id in bed_devices():
        try:
            payload = report.generate_report(device_id, report_date)
        except Exception as error:  # 单台失败不影响其余设备
            logger.warning("预生成报告跳过 device=%s: %s", device_id, error)
            continue
        if not payload.get("cached"):
            generated += 1
            logger.info(
                "预生成报告完成 device=%s date=%s generated_by=%s model=%s",
                device_id,
                report_date,
                payload.get("generated_by"),
                payload.get("model"),
            )
    return generated


def _loop() -> None:
    done_date = None
    while True:
        moment = datetime.now().astimezone()
        today = moment.date()
        trigger = moment.replace(
            hour=_pregen_hour(), minute=DEFAULT_MINUTE, second=0, microsecond=0
        )
        # 每天只跑一次；服务重启后若已过触发时刻，会补跑当天那一次
        if moment >= trigger and done_date != today:
            try:
                count = run_once(moment)
                logger.info("预生成任务结束 date=%s 新生成 %d 份", today, count)
            except Exception:
                logger.exception("预生成任务异常")
            done_date = today
        time.sleep(_interval_sec())


def start() -> None:
    global _thread
    if _thread is not None:
        return
    _thread = threading.Thread(target=_loop, name="report-pregen", daemon=True)
    _thread.start()
    logger.info(
        "夜间报告预生成已启动：每天 %02d:%02d 之后生成，检查间隔 %.0f 秒",
        _pregen_hour(),
        DEFAULT_MINUTE,
        _interval_sec(),
    )