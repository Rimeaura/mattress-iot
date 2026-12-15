"""SQLite 落库：按服务拆成宽表。

EnvService -> env_readings          (temperature / humidity / light / env_status)
BedMonitor -> bed_monitor_readings  (压力板 14 项 + 加速度板 8 项，按 device_id 区分)

存储位置默认是项目根目录的 data/iot.db，可用环境变量 SQLITE_PATH 覆盖。
"""

import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("iot.storage")
#path（__file__ 是当前模块的文件路径, resolve() 解析为绝对路径, parents[2] 是上一级目录）
_DEFAULT_DB = Path(__file__).resolve().parents[2] / "data" / "iot.db"

#expanduser() 是展开 ~ 为用户目录，起到兼容不同平台的路径格式的作用
def _db_path() -> Path:
    """每次取路径，保证 .env / 环境变量在导入之后再加载也能生效。"""
    return Path(os.getenv("SQLITE_PATH", str(_DEFAULT_DB))).expanduser()


SCHEMA = """
CREATE TABLE IF NOT EXISTS env_readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id   TEXT    NOT NULL,
    temperature REAL,
    humidity    REAL,
    light       INTEGER,
    env_status  INTEGER,
    fan_status  INTEGER,
    event_time  TEXT,
    received_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_env_device_time
    ON env_readings (device_id, received_at);
-- 表达式索引：查询统一按 COALESCE(event_time, received_at) 排序与过滤
CREATE INDEX IF NOT EXISTS idx_env_device_ts
    ON env_readings (device_id, COALESCE(event_time, received_at));

CREATE TABLE IF NOT EXISTS bed_monitor_readings (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id          TEXT    NOT NULL,
    bed_state          TEXT,
    load_presence      TEXT,
    confidence         TEXT,
    last_event         TEXT,
    alert_type         TEXT,
    sensor_status      TEXT,
    head_shoulder_raw  INTEGER,
    head_shoulder_net  INTEGER,
    waist_hip_raw      INTEGER,
    waist_hip_net      INTEGER,
    total_net_pressure INTEGER,
    waist_hip_ratio    REAL,
    last_event_sec     INTEGER,
    run_sec            INTEGER,
    accel_x            INTEGER,
    accel_y            INTEGER,
    accel_z            INTEGER,
    motion_peak_mg     INTEGER,
    motion_state       TEXT,
    motion_count_10s   INTEGER,
    event_time         TEXT,
    received_at        TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bed_monitor_device_time
    ON bed_monitor_readings (device_id, received_at);
CREATE INDEX IF NOT EXISTS idx_bed_device_ts
    ON bed_monitor_readings (device_id, COALESCE(event_time, received_at));

-- 幂等：同一设备同一事件时间只保留一行。
-- 去重与唯一索引改由 _migrate_unique_indexes() 一次性完成，避免每次启动全表扫描。

-- 派生区间：由原始读数加工出的在床状态、体动片段与告警区间。
CREATE TABLE IF NOT EXISTS bed_event (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id    TEXT    NOT NULL,
    kind         TEXT    NOT NULL,   -- BED_SESSION / MOTION_SEGMENT / ALERT
    start_time   TEXT    NOT NULL,
    end_time     TEXT,               -- NULL 表示仍在进行
    duration_sec INTEGER,
    state        TEXT,               -- BED_SESSION 的状态：LYING / SITTING / ...
    peak_mg      INTEGER,            -- MOTION_SEGMENT 的运动峰值
    event_count  INTEGER,            -- MOTION_SEGMENT 的采样条数
    reason       TEXT,               -- ALERT 的告警类型
    rule_version TEXT    NOT NULL,
    derived_at   TEXT    NOT NULL,
    UNIQUE (device_id, kind, start_time)
);
CREATE INDEX IF NOT EXISTS idx_bed_event_device_kind
    ON bed_event (device_id, kind, start_time);
CREATE INDEX IF NOT EXISTS idx_bed_event_kind_time
    ON bed_event (kind, start_time);

-- 派生游标：记录每个设备已加工到的原始表最大 id，避免重复全量计算。
CREATE TABLE IF NOT EXISTS derive_state (
    device_id    TEXT PRIMARY KEY,
    last_bed_id  INTEGER NOT NULL DEFAULT 0,
    derived_at   TEXT,
    state        TEXT,              -- 三台状态机的内部状态（JSON），增量加工用
    rule_version TEXT               -- 规则版本变化时触发全量重建
);

-- 夜间报告缓存：同一设备同一晚只生成一次，避免重复调用大模型。
CREATE TABLE IF NOT EXISTS bed_report (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id    TEXT NOT NULL,
    report_date  TEXT NOT NULL,   -- 本地日期 YYYY-MM-DD，指“醒来那天”
    payload      TEXT NOT NULL,   -- 完整响应 JSON
    model        TEXT,            -- ai 模式的模型名，规则模式为 rules
    created_at   TEXT NOT NULL,
    UNIQUE (device_id, report_date)
);
"""

# 指标名 -> (表名, 列名, 单位)；查询接口的 metric 白名单，为了
METRICS = {
    "temperature": ("env_readings", "temperature", "℃"),
    "humidity": ("env_readings", "humidity", "%RH"),
    "light": ("env_readings", "light", "lux"),
    "env_status": ("env_readings", "env_status", None),
    "accel_x": ("bed_monitor_readings", "accel_x", None),
    "accel_y": ("bed_monitor_readings", "accel_y", None),
    "accel_z": ("bed_monitor_readings", "accel_z", None),
    "motion_peak_mg": ("bed_monitor_readings", "motion_peak_mg", "0.001g"),
    "motion_count_10s": ("bed_monitor_readings", "motion_count_10s", "次"),
    "head_shoulder_raw": ("bed_monitor_readings", "head_shoulder_raw", "码"),
    "head_shoulder_net": ("bed_monitor_readings", "head_shoulder_net", "码"),
    "waist_hip_raw": ("bed_monitor_readings", "waist_hip_raw", "码"),
    "waist_hip_net": ("bed_monitor_readings", "waist_hip_net", "码"),
    "total_net_pressure": ("bed_monitor_readings", "total_net_pressure", "码"),
    "waist_hip_ratio": ("bed_monitor_readings", "waist_hip_ratio", None),
    "run_sec": ("bed_monitor_readings", "run_sec", "秒"),
    "last_event_sec": ("bed_monitor_readings", "last_event_sec", "秒"),
}

# 加速度板运动状态取值（FR-02），用于筛选体动事件
MOTION_STATES = ("MOVING",)


def _to_int(value):
    return int(float(value))


# 服务名 -> (表名, {属性名: (列名, 类型转换)})
SERVICE_TABLES = {
    "EnvService": (
        "env_readings",
        {
            "temperature": ("temperature", float),
            "humidity": ("humidity", float),
            "light": ("light", _to_int),
            "env_status": ("env_status", _to_int),
            "fan_status": ("fan_status", _to_int),
        },
    ),
    "BedMonitor": (
        "bed_monitor_readings",
        {
            "bedState": ("bed_state", str),
            "loadPresence": ("load_presence", str),
            "confidence": ("confidence", str),
            "lastEvent": ("last_event", str),
            "alertType": ("alert_type", str),
            "sensorStatus": ("sensor_status", str),
            "headShoulderRaw": ("head_shoulder_raw", _to_int),
            "headShoulderNet": ("head_shoulder_net", _to_int),
            "waistHipRaw": ("waist_hip_raw", _to_int),
            "waistHipNet": ("waist_hip_net", _to_int),
            "totalNetPressure": ("total_net_pressure", _to_int),
            "waistHipRatio": ("waist_hip_ratio", float),
            "lastEventSec": ("last_event_sec", _to_int),
            "runSec": ("run_sec", _to_int),
            "accelX": ("accel_x", _to_int),
            "accelY": ("accel_y", _to_int),
            "accelZ": ("accel_z", _to_int),
            "motionPeakMg": ("motion_peak_mg", _to_int),
            "motionState": ("motion_state", str),
            "motionCount10s": ("motion_count_10s", _to_int),
        },
    ),
}

_init_lock = threading.Lock()
_initialized = False

# 每线程复用一个连接：sqlite3 连接不能跨线程共享，而一次看板请求会打好几次查询，
# 每次新建连接既费时又要重复设 WAL（需要拿锁），容易和派生线程的写入互相阻塞。
_local = threading.local()


def _connect() -> sqlite3.Connection:
    """取当前线程的连接；数据库路径变化（如测试切换 SQLITE_PATH）时自动重开。"""
    path = _db_path()
    cached = getattr(_local, "connection", None)
    if cached is not None:
        if getattr(_local, "path", None) == path:
            return cached
        cached.close()
    conn = sqlite3.connect(path, timeout=5)
    _local.connection = conn
    _local.path = path
    return conn


@contextmanager
def _connection():
    """借出当前线程共享的连接，用完不关闭，交给进程退出回收。"""
    yield _connect()


def _now() -> str:
    """UTC 的 ISO 8601 文本（毫秒精度），与 event_time 保持同一格式。

    统一用 UTC 且固定毫秒精度，字符串顺序才等于时间顺序，
    ``ORDER BY COALESCE(event_time, received_at)`` 才能用上索引。
    """
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _normalize_ts(value) -> str | None:
    """统一时间格式：IoTDA 的 yyyyMMddTHHmmssZ 或 ISO 8601 都转成 UTC ISO 8601。

    平台给的是紧凑 UTC 格式，直接存进 SQLite 后 datetime() 解析不了，
    会导致按时间范围查询漏数据。

    输出一律是 UTC + 毫秒精度，保证不同来源的时间可以直接按字符串比较。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    if len(text) == 16 and text[8] == "T" and text.endswith("Z"):
        try:
            parsed = datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            return parsed.isoformat(timespec="milliseconds")
        except ValueError:
            pass

    try:
        parsed = datetime.fromisoformat(text.replace("z", "Z").replace("Z", "+00:00"))
    except ValueError:
        logger.warning("无法解析时间 %r，按原样存储", value)
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def init_db() -> None:
    global _initialized
    if _initialized:
        return
    with _init_lock:
        if _initialized:
            return
        db_path = _db_path()
        # 确保目录存在
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with _connection() as conn, conn:
            # WAL 是库文件上的持久属性，进程内设置一次即可
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            _migrate(conn)
            _apply_migrations(conn)
        _initialized = True
        logger.info("SQLite 就绪: %s", db_path)


def _migrate(conn: sqlite3.Connection) -> None:
    """给已存在的库补列；CREATE TABLE IF NOT EXISTS 不会改动旧表结构。"""
    env_columns = {row[1] for row in conn.execute("PRAGMA table_info(env_readings)")}
    if "fan_status" not in env_columns:
        conn.execute("ALTER TABLE env_readings ADD COLUMN fan_status INTEGER")
        logger.info("迁移：env_readings 增加 fan_status 列")


# 表结构版本记录在 PRAGMA user_version 里；新增迁移时追加 (版本号, 函数)
_SCHEMA_VERSION = 2


def _migrate_unique_indexes(conn: sqlite3.Connection) -> None:
    """一次性去重并建立 (device_id, event_time) 唯一索引。

    这段 SQL 原先写在 SCHEMA 中，每次进程启动都要对两张表做全表去重，
    数据量上来后启动会被明显拖慢；改成版本化迁移后只在升级时执行一次。
    """
    for table, index in (
        ("env_readings", "ux_env_device_event"),
        ("bed_monitor_readings", "ux_bed_monitor_device_event"),
    ):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (index,)
        ).fetchone()
        if exists:
            # 索引已存在说明不可能有重复，跳过全表去重
            continue
        conn.execute(
            f"DELETE FROM {table} WHERE event_time IS NOT NULL AND id NOT IN ("
            f"SELECT MIN(id) FROM {table} WHERE event_time IS NOT NULL "
            "GROUP BY device_id, event_time)"
        )
        conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {table} (device_id, event_time)"
        )
        logger.info("迁移：%s 去重并建立唯一索引 %s", table, index)


def _migrate_derive_state(conn: sqlite3.Connection) -> None:
    """给旧库的 derive_state 补增量加工所需的列。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(derive_state)")}
    if "state" not in columns:
        conn.execute("ALTER TABLE derive_state ADD COLUMN state TEXT")
    if "rule_version" not in columns:
        conn.execute("ALTER TABLE derive_state ADD COLUMN rule_version TEXT")
    logger.info("迁移：derive_state 增加 state / rule_version 列")


_MIGRATIONS = {1: _migrate_unique_indexes, 2: _migrate_derive_state}


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """按 PRAGMA user_version 执行尚未应用的结构迁移。"""
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current >= _SCHEMA_VERSION:
        return
    for version in range(current + 1, _SCHEMA_VERSION + 1):
        migration = _MIGRATIONS.get(version)
        if migration is not None:
            migration(conn)
    conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    logger.info("数据库结构已迁移到 v%d", _SCHEMA_VERSION)


def _convert(value, conv):
    if value is None:
        return None
    try:
        return conv(value)
    except (TypeError, ValueError):
        return None


# 固件新增字段或出现未知服务时，同一类问题只提醒一次，避免每条推送刷屏
_warned_once: set[str] = set()
_warn_lock = threading.Lock()


def _warn_once(key: str, message: str, *args) -> None:
    with _warn_lock:
        if key in _warned_once:
            return
        _warned_once.add(key)
    logger.warning(message, *args)


def save_services(device_id: str, services: list[dict], event_time: str | None = None) -> int:
    """把一条推送里的各服务属性写入对应宽表，返回写入行数。"""
    if not device_id or not services:
        return 0

    init_db()
    now = _now()

    pending = []
    for service in services:
        service_id = service.get("service_id")
        mapping = SERVICE_TABLES.get(service_id)
        if mapping is None:
            _warn_once(
                f"service:{service_id}",
                "未知服务 %s，跳过落库: %.300s",
                service_id,
                service.get("properties"),
            )
            continue

        table, columns = mapping
        properties = service.get("properties") or {}
        # 过滤掉未映射的属性
        unknown = set(properties) - set(columns)
        if unknown:
            names = ", ".join(sorted(unknown))
            _warn_once(
                f"props:{service_id}:{names}",
                "服务 %s 有未映射属性，已忽略: %s",
                service_id,
                names,
            )

        row = {}
        for prop, (col, conv) in columns.items():
            value = properties.get(prop)
            row[col] = _convert(value, conv)
            if value is not None and row[col] is None:
                _warn_once(
                    f"convert:{service_id}:{prop}",
                    "服务 %s 属性 %s 的值 %r 无法按 %s 转换，存 NULL",
                    service_id,
                    prop,
                    value,
                    conv.__name__,
                )
        row["device_id"] = device_id
        row["event_time"] = _normalize_ts(service.get("event_time") or event_time) or now
        row["received_at"] = now
        pending.append((table, row))

    if not pending:
        return 0

    with _connection() as conn, conn:
        inserted = 0
        for table, row in pending:
            placeholders = ", ".join("?" for _ in row)
            cursor = conn.execute(
                f"INSERT OR IGNORE INTO {table} ({', '.join(row)}) VALUES ({placeholders})",
                list(row.values()),
            )
            inserted += cursor.rowcount
    skipped = len(pending) - inserted
    if skipped:
        logger.debug("已写入 %d 条服务记录，忽略 %d 条重复上报", inserted, skipped)
    else:
        logger.debug("已写入 %d 条服务记录", inserted)
    return inserted


# ---------------------------------------------------------------------------
# 查询接口（/api/v1）使用的只读函数
# ---------------------------------------------------------------------------

_ALLOWED_TABLES = ("env_readings", "bed_monitor_readings")

# 用于区分床体两类设备的非空标记列，同时充当白名单防注入
_RAW_MARKERS = ("bed_state", "accel_x", "motion_state", "alert_type")


def _check_table(table: str) -> None:
    """表名会拼进 SQL，限定在白名单内。"""
    if table not in _ALLOWED_TABLES:
        raise ValueError(f"不支持的表: {table}")


def _rows_to_dicts(cursor, rows) -> list[dict]:
    columns = [item[0] for item in cursor.description]
    return [dict(zip(columns, row)) for row in rows]


def query_devices() -> list[dict]:
    """设备列表：汇总两张读数表中的 device_id、最后事件时间与数据类型。

    当前没有设备注册流程，设备清单由实际上报数据派生。

    ``last_event_at`` 是设备侧的事件时间（UTC ISO 8601），用于判断设备是否真在
    上报；``last_received_at`` 是后端收到的时间。断线重连后补传的历史消息会让
    后者变新、前者仍旧，所以在线判定必须用前者。
    """
    init_db()
    # strftime 统一成 UTC，保证多个时区偏移的字符串可以直接比较大小
    sql = """
        SELECT device_id,
               MAX(strftime('%Y-%m-%dT%H:%M:%SZ',
                            COALESCE(event_time, received_at))) AS last_event_at,
               MAX(strftime('%Y-%m-%dT%H:%M:%SZ', received_at))     AS last_received_at,
               MAX(src = 'env') AS has_env,
               MAX(src = 'bed') AS has_bed
        FROM (
            SELECT device_id, received_at, event_time, 'env' AS src FROM env_readings
            UNION ALL
            SELECT device_id, received_at, event_time, 'bed' AS src FROM bed_monitor_readings
        )
        GROUP BY device_id
        ORDER BY last_event_at DESC
    """
    with _connection() as conn:
        rows = conn.execute(sql).fetchall()
    return [
        {
            "device_id": device_id,
            "last_event_at": last_event_at,
            "last_received_at": last_received_at,
            "has_env": bool(has_env),
            "has_bed": bool(has_bed),
        }
        for device_id, last_event_at, last_received_at, has_env, has_bed in rows
    ]


def device_exists(device_id: str) -> bool:
    """设备是否有过任何上报记录（当前没有注册表，只能由数据反推）。"""
    init_db()
    with _connection() as conn:
        for table in _ALLOWED_TABLES:
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE device_id = ? LIMIT 1", (device_id,)
            ).fetchone()
            if row:
                return True
    return False


def query_latest(device_id: str, table: str) -> dict | None:
    """指定设备在某张宽表中最新的那条记录，不含自增 id。"""
    _check_table(table)
    init_db()
    with _connection() as conn:
        cursor = conn.execute(
            "SELECT * FROM "
            f"{table} WHERE device_id = ? "
            "ORDER BY COALESCE(event_time, received_at) DESC, id DESC LIMIT 1",
            (device_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        columns = [item[0] for item in cursor.description]
    return {column: value for column, value in zip(columns, row) if column != "id"}


def query_latest_bed(device_id: str | None = None, marker: str = "bed_state") -> dict | None:
    """床体某一类设备的最新一帧。

    marker 用非空字段区分设备：压力板用 bed_state，加速度板用 accel_x。
    某一侧没有数据时返回 None，由接口层决定如何展示。
    """
    if marker not in ("bed_state", "accel_x"):
        raise ValueError(f"不支持的标记列: {marker}")
    init_db()
    sql = f"SELECT * FROM bed_monitor_readings WHERE {marker} IS NOT NULL"
    params: list = []
    if device_id:
        sql += " AND device_id = ?"
        params.append(device_id)
    sql += " ORDER BY COALESCE(event_time, received_at) DESC, id DESC LIMIT 1"
    with _connection() as conn:
        cursor = conn.execute(sql, params)
        row = cursor.fetchone()
        if row is None:
            return None
        columns = [item[0] for item in cursor.description]
    return {column: value for column, value in zip(columns, row) if column != "id"}


def query_latest_env(device_id: str | None = None) -> dict | None:
    """环境表最新一帧；不指定设备时取全表最新，用于缺省设备解析。"""
    init_db()
    sql = "SELECT * FROM env_readings WHERE 1 = 1"
    params: list = []
    if device_id:
        sql += " AND device_id = ?"
        params.append(device_id)
    sql += " ORDER BY COALESCE(event_time, received_at) DESC, id DESC LIMIT 1"
    with _connection() as conn:
        cursor = conn.execute(sql, params)
        row = cursor.fetchone()
        if row is None:
            return None
        columns = [item[0] for item in cursor.description]
    return {column: value for column, value in zip(columns, row) if column != "id"}


# 环境节点异常通道用占位值上报（温度/湿度 -999.0，光照 -1），
# 历史曲线与统计必须剔除，否则会把曲线拉偏。
_ENV_SENTINEL_SQL = {
    "temperature": "temperature > -900",
    "humidity": "humidity > -900",
    "light": "light >= 0",
}


def query_history(
    device_id: str,
    table: str,
    column: str,
    start: str | None = None,
    end: str | None = None,
) -> list[dict]:
    """按时间顺序返回某指标的历史点，时间取 event_time，缺失时回退 received_at。"""
    _check_table(table)
    init_db()
    ts_expr = "COALESCE(event_time, received_at)"
    sql = (
        f"SELECT {ts_expr} AS ts, {column} AS value FROM {table} "
        f"WHERE device_id = ? AND {column} IS NOT NULL"
    )
    if table == "env_readings" and column in _ENV_SENTINEL_SQL:
        sql += f" AND {_ENV_SENTINEL_SQL[column]}"
    params: list = [device_id]
    # 时间参数已由接口层归一成 UTC ISO 8601，可直接与存储值按字符串比较
    if start:
        sql += f" AND {ts_expr} >= ?"
        params.append(start)
    if end:
        sql += f" AND {ts_expr} <= ?"
        params.append(end)
    sql += f" ORDER BY {ts_expr}, id"
    with _connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [{"time": ts, "value": value} for ts, value in rows]


# 各读数表的标称上报周期：用于估算完整率与判定丢帧
_READING_PERIOD_SEC = {"bed_monitor_readings": 2.0, "env_readings": 30.0}
# 后端接收时间比设备事件时间晚超过该秒数，视为积压后补传
LATE_THRESHOLD_SEC = 30.0


def _epoch_seconds(value) -> float | None:
    """把库内的 ISO 8601 时间转成 epoch 秒，无法解析时返回 None。"""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def query_quality(device_id: str, start: str, end: str) -> dict | None:
    """统计设备在时间窗内的上报质量。

    - 完整率：实际帧数 ÷ (窗口秒数 ÷ 标称周期)，上限 1.0
    - 丢帧：相邻两帧间隔超过 2 个标称周期
    - 补传：后端接收时间比设备事件时间晚 30 秒以上
    - 时钟偏移：接收时间与事件时间差值的中位数（含传输延迟，正常应接近 0；
      设备未上报 event_time 时该值无意义，看 missing_event_time）

    设备不在任何宽表中时返回 None，由接口层转成 404。
    """
    init_db()
    ts_expr = "COALESCE(event_time, received_at)"
    start_sec = _epoch_seconds(start)
    end_sec = _epoch_seconds(end)

    for table, source in (("bed_monitor_readings", "bed"), ("env_readings", "env")):
        with _connection() as conn:
            exists = conn.execute(
                f"SELECT 1 FROM {table} WHERE device_id = ? LIMIT 1", (device_id,)
            ).fetchone()
            if not exists:
                continue
            rows = conn.execute(
                f"SELECT event_time, received_at FROM {table} "
                f"WHERE device_id = ? AND {ts_expr} >= ? AND {ts_expr} <= ? "
                f"ORDER BY {ts_expr}, id",
                (device_id, start, end),
            ).fetchall()

        period = _READING_PERIOD_SEC[table]
        stamps: list[float] = []
        offsets: list[float] = []
        missing = 0
        late = 0
        for event_time, received_at in rows:
            received = _epoch_seconds(received_at)
            event = _epoch_seconds(event_time)
            if event is None:
                missing += 1
                event = received
            if event is None:
                continue
            stamps.append(event)
            if received is not None:
                delay = received - event
                offsets.append(delay)
                if delay > LATE_THRESHOLD_SEC:
                    late += 1

        elapsed = max(0.0, (end_sec or 0.0) - (start_sec or 0.0))
        expected = int(elapsed / period) if period > 0 else 0
        gaps = [b - a for a, b in zip(stamps, stamps[1:]) if b - a > period * 2]
        offsets.sort()
        return {
            "source": source,
            "period_sec": period,
            "frames": len(rows),
            "expected_frames": expected,
            "completeness": round(min(1.0, len(rows) / expected), 3) if expected else None,
            "gap_count": len(gaps),
            "max_gap_sec": round(max(gaps), 1) if gaps else 0.0,
            "late_frames": late,
            "missing_event_time": missing,
            "clock_offset_sec": round(offsets[len(offsets) // 2], 2) if offsets else None,
        }
    return None


def query_bed_events(
    device_id: str | None = None,
    start: str | None = None,
    end: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[int, list[dict]]:
    """体动事件：motion_state 为 MOVING 的上报记录，返回 (总数, 当前页)。"""
    init_db()
    ts_expr = "COALESCE(event_time, received_at)"
    placeholders = ", ".join("?" for _ in MOTION_STATES)
    where = f"motion_state IN ({placeholders})"
    params: list = list(MOTION_STATES)
    if device_id:
        where += " AND device_id = ?"
        params.append(device_id)
    if start:
        where += f" AND {ts_expr} >= ?"
        params.append(start)
    if end:
        where += f" AND {ts_expr} <= ?"
        params.append(end)

    with _connection() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM bed_monitor_readings WHERE {where}", params
        ).fetchone()[0]
        cursor = conn.execute(
            "SELECT id, device_id, motion_state, motion_count_10s, motion_peak_mg, "
            f"event_time, received_at FROM bed_monitor_readings WHERE {where} "
            f"ORDER BY {ts_expr} DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        items = _rows_to_dicts(cursor, cursor.fetchall())
    return total, items


# ---------------------------------------------------------------------------
# 派生数据（bed_event）：原始读数的读取、区间替换与查询
# ---------------------------------------------------------------------------

_DERIVED_KINDS = ("BED_SESSION", "MOTION_SEGMENT", "ALERT")

# 显式列名，避免 SELECT * 把内部列带进查询结果
_BED_EVENT_COLUMNS = (
    "id",
    "device_id",
    "kind",
    "start_time",
    "end_time",
    "duration_sec",
    "state",
    "peak_mg",
    "event_count",
    "reason",
    "rule_version",
    "derived_at",
)
_BED_EVENT_SELECT = ", ".join(_BED_EVENT_COLUMNS)

# 同一张床的多块板按 device_id 后缀归为一组
BED_ROLE_SUFFIXES = ("-pressure", "-accel")


def bed_group(device_id: str) -> str:
    """把同一张床的板子归为一组：``bed-pressure`` / ``bed-accel`` -> ``bed``。

    没有已知后缀的 device_id 自成一组，保证单设备场景行为不变。
    """
    value = (device_id or "").strip()
    for suffix in BED_ROLE_SUFFIXES:
        if value.endswith(suffix):
            return value[: -len(suffix)]
    return value


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def bed_device_watermarks() -> list[tuple[str, int]]:
    """每个床体设备在原始表中的最大 id，用于判断是否有新数据待加工。"""
    init_db()
    with _connection() as conn:
        rows = conn.execute(
            "SELECT device_id, MAX(id) FROM bed_monitor_readings GROUP BY device_id"
        ).fetchall()
    return [(device_id, int(max_id or 0)) for device_id, max_id in rows]


def get_derived_watermark(device_id: str) -> int:
    init_db()
    with _connection() as conn:
        row = conn.execute(
            "SELECT last_bed_id FROM derive_state WHERE device_id = ?", (device_id,)
        ).fetchone()
    return int(row[0]) if row else 0


def get_derive_progress(device_id: str) -> dict | None:
    """读取增量加工进度：已处理到的原始 id 与状态机状态的原始 JSON。

    ``state_json`` 为 None 表示旧库还没跑过增量，调用方应退回全量重建。
    """
    init_db()
    with _connection() as conn:
        row = conn.execute(
            "SELECT last_bed_id, state, rule_version FROM derive_state WHERE device_id = ?",
            (device_id,),
        ).fetchone()
    if row is None:
        return None
    return {"last_bed_id": int(row[0] or 0), "state_json": row[1], "rule_version": row[2]}


def fetch_bed_rows_after(device_id: str, after_id: int) -> list[dict]:
    """只取水位之后的新行，供增量加工使用（按入库顺序，调用方负责按时间排序）。"""
    init_db()
    sql = """
        SELECT id, device_id, bed_state, alert_type, sensor_status,
               motion_state, motion_peak_mg, motion_count_10s,
               event_time, received_at
        FROM bed_monitor_readings
        WHERE device_id = ? AND id > ?
        ORDER BY id
    """
    with _connection() as conn:
        cursor = conn.execute(sql, (device_id, after_id))
        return _rows_to_dicts(cursor, cursor.fetchall())


def fetch_bed_rows(device_id: str) -> list[dict]:
    """按时间顺序取出某设备的全部原始床体读数（已去重）。"""
    init_db()
    sql = """
        SELECT id, device_id, bed_state, alert_type, sensor_status,
               motion_state, motion_peak_mg, motion_count_10s,
               event_time, received_at
        FROM bed_monitor_readings
        WHERE device_id = ?
        ORDER BY COALESCE(event_time, received_at), id
    """
    with _connection() as conn:
        cursor = conn.execute(sql, (device_id,))
        return _rows_to_dicts(cursor, cursor.fetchall())


def fetch_recent_bed_rows(device_id: str, seconds: int = 60) -> list[dict]:
    """取出最近一段时间内的压力板读数，用于实时判断尚未成型的候选状态。"""
    init_db()
    since = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(
        timespec="milliseconds"
    )
    sql = """
        SELECT id, device_id, bed_state, event_time, received_at
        FROM bed_monitor_readings
        WHERE device_id = ?
          AND COALESCE(event_time, received_at) >= ?
        ORDER BY COALESCE(event_time, received_at) DESC, id DESC
        LIMIT 200
    """
    with _connection() as conn:
        cursor = conn.execute(sql, (device_id, since))
        rows = _rows_to_dicts(cursor, cursor.fetchall())
    rows.reverse()
    return rows


def _event_rows(device_id: str, events: list[dict], now: str) -> list[tuple]:
    return [
        (
            device_id,
            event["kind"],
            event["start_time"],
            event.get("end_time"),
            event.get("duration_sec"),
            event.get("state"),
            event.get("peak_mg"),
            event.get("event_count"),
            event.get("reason"),
            event["rule_version"],
            now,
        )
        for event in events
    ]


# 增量 upsert：同一区间的起点不变，只更新结束时间、时长与峰值等可变字段
_UPSERT_BED_EVENT = (
    "INSERT INTO bed_event "
    "(device_id, kind, start_time, end_time, duration_sec, state, "
    " peak_mg, event_count, reason, rule_version, derived_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(device_id, kind, start_time) DO UPDATE SET "
    "end_time = excluded.end_time, duration_sec = excluded.duration_sec, "
    "state = excluded.state, peak_mg = excluded.peak_mg, "
    "event_count = excluded.event_count, reason = excluded.reason, "
    "rule_version = excluded.rule_version, derived_at = excluded.derived_at"
)


def _write_progress(conn: sqlite3.Connection, device_id: str, last_bed_id: int,
                    state_json: str | None, rule_version: str | None, now: str) -> None:
    conn.execute(
        "INSERT INTO derive_state (device_id, last_bed_id, derived_at, state, rule_version) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(device_id) DO UPDATE SET "
        "last_bed_id = excluded.last_bed_id, derived_at = excluded.derived_at, "
        "state = excluded.state, rule_version = excluded.rule_version",
        (device_id, last_bed_id, now, state_json, rule_version),
    )


def replace_bed_events(device_id: str, events: list[dict], last_bed_id: int,
                       state_json: str | None = None,
                       rule_version: str | None = None) -> None:
    """整设备替换派生区间：补传、乱序或规则变更后都能得到一致结果。"""
    init_db()
    now = _now()
    rows = _event_rows(device_id, events, now)
    with _connection() as conn, conn:
        conn.execute("DELETE FROM bed_event WHERE device_id = ?", (device_id,))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO bed_event "
                "(device_id, kind, start_time, end_time, duration_sec, state, "
                " peak_mg, event_count, reason, rule_version, derived_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        _write_progress(conn, device_id, last_bed_id, state_json, rule_version, now)


def upsert_bed_events(device_id: str, events: list[dict], last_bed_id: int,
                      state_json: str, rule_version: str) -> None:
    """增量写入：只 upsert 本轮涉及的区间，其余历史区间保持原样。

    未结束的区间会带着 ``end_time = NULL`` 的时长快照反复写入，
    靠 ``UNIQUE(device_id, kind, start_time)`` 原地更新，不会产生重复行。
    """
    init_db()
    now = _now()
    rows = _event_rows(device_id, events, now)
    with _connection() as conn, conn:
        if rows:
            conn.executemany(_UPSERT_BED_EVENT, rows)
        _write_progress(conn, device_id, last_bed_id, state_json, rule_version, now)


def _derived_where(device_id: str | None, kind: str, start: str | None, end: str | None):
    where = ["kind = ?"]
    params: list = [kind]
    if device_id:
        where.append("device_id = ?")
        params.append(device_id)
    if start:
        where.append("(end_time IS NULL OR datetime(end_time) >= datetime(?))")
        params.append(start)
    if end:
        where.append("datetime(start_time) <= datetime(?)")
        params.append(end)
    return " AND ".join(where), params


def _group_where(group: str, kind: str, start: str | None, end: str | None):
    """按设备组过滤：同一张床的压力板与加速度板一起返回。"""
    where = ["kind = ?", "(device_id = ? OR device_id LIKE ?)"]
    params: list = [kind, group, f"{group}-%"]
    if start:
        where.append("(end_time IS NULL OR datetime(end_time) >= datetime(?))")
        params.append(start)
    if end:
        where.append("datetime(start_time) <= datetime(?)")
        params.append(end)
    return " AND ".join(where), params


def motion_daily_counts(
    device_id: str | None, start: str | None, end: str | None
) -> list[dict]:
    """按本地自然日统计体动次数：一次体动 = 一个 ``MOTION_SEGMENT`` 片段。

    按片段**开始时间**归属日期，跨零点的片段算在开始那天。
    """
    init_db()
    where = ["kind = ?"]
    params: list = ["MOTION_SEGMENT"]
    if device_id:
        group = bed_group(device_id)
        where.append("(device_id = ? OR device_id LIKE ?)")
        params.extend([group, f"{group}-%"])
    if start:
        where.append("datetime(start_time) >= datetime(?)")
        params.append(start)
    if end:
        where.append("datetime(start_time) <= datetime(?)")
        params.append(end)
    with _connection() as conn:
        rows = conn.execute(
            f"SELECT start_time FROM bed_event WHERE {' AND '.join(where)}", params
        ).fetchall()
    counts: dict[str, int] = {}
    for (raw,) in rows:
        moment = _parse_dt(raw)
        if moment is None:
            continue
        key = moment.astimezone().strftime("%Y-%m-%d")
        counts[key] = counts.get(key, 0) + 1
    return [{"date": key, "count": value} for key, value in sorted(counts.items())]


def query_derived_events(
    device_id: str | None,
    kind: str,
    start: str | None = None,
    end: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> tuple[int, list[dict]]:
    """查询某类派生区间，返回 (总数, 按开始时间倒序的当前页)。"""
    if kind not in _DERIVED_KINDS:
        raise ValueError(f"不支持的派生类型: {kind}")
    init_db()
    where, params = _derived_where(device_id, kind, start, end)
    with _connection() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM bed_event WHERE {where}", params
        ).fetchone()[0]
        cursor = conn.execute(
            f"SELECT {_BED_EVENT_SELECT} FROM bed_event WHERE {where} "
            "ORDER BY start_time DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        items = _rows_to_dicts(cursor, cursor.fetchall())
    return total, items


def bed_event_list(
    kind: str,
    start: str | None = None,
    end: str | None = None,
    device_id: str | None = None,
    group: str | None = None,
) -> list[dict]:
    """按开始时间升序返回匹配区间（不分页），用于合并、配对与分桶。

    传 ``group`` 时按设备组过滤，同一张床的压力板与加速度板一起返回。
    """
    if kind not in _DERIVED_KINDS:
        raise ValueError(f"不支持的派生类型: {kind}")
    init_db()
    if group:
        where, params = _group_where(group, kind, start, end)
    else:
        where, params = _derived_where(device_id, kind, start, end)
    with _connection() as conn:
        cursor = conn.execute(
            f"SELECT {_BED_EVENT_SELECT} FROM bed_event WHERE {where} "
            "ORDER BY start_time, id",
            params,
        )
        return _rows_to_dicts(cursor, cursor.fetchall())


def bed_event_spans(
    device_id: str | None,
    kind: str,
    start: str | None = None,
    end: str | None = None,
) -> list[tuple[str, str | None, str | None]]:
    """返回匹配区间的 (start_time, end_time, state)，不受分页限制，用于全量聚合。"""
    if kind not in _DERIVED_KINDS:
        raise ValueError(f"不支持的派生类型: {kind}")
    init_db()
    where, params = _derived_where(device_id, kind, start, end)
    with _connection() as conn:
        rows = conn.execute(
            f"SELECT start_time, end_time, state FROM bed_event WHERE {where}", params
        ).fetchall()
    return [(start, end, state) for start, end, state in rows]


def bed_event_peak_mg(
    device_id: str | None,
    kind: str,
    start: str | None = None,
    end: str | None = None,
) -> int | None:
    """匹配区间内的运动峰值，不受分页限制。"""
    if kind not in _DERIVED_KINDS:
        raise ValueError(f"不支持的派生类型: {kind}")
    init_db()
    where, params = _derived_where(device_id, kind, start, end)
    with _connection() as conn:
        row = conn.execute(
            f"SELECT MAX(peak_mg) FROM bed_event WHERE {where}", params
        ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def fetch_open_events() -> list[dict]:
    """所有 end_time 为空的派生区间（可能属于已静默的设备）。"""
    init_db()
    with _connection() as conn:
        cursor = conn.execute(
            "SELECT id, device_id, kind, start_time FROM bed_event "
            "WHERE end_time IS NULL ORDER BY start_time"
        )
        return _rows_to_dicts(cursor, cursor.fetchall())


def last_raw_ts(device_id: str, marker: str) -> datetime | None:
    """该设备某一类原始读数的最新时间（event_time 优先，缺失回退接收时间）。"""
    if marker not in _RAW_MARKERS:
        raise ValueError(f"不支持的标记列: {marker}")
    init_db()
    with _connection() as conn:
        row = conn.execute(
            f"SELECT MAX(COALESCE(event_time, received_at)) FROM bed_monitor_readings "
            f"WHERE device_id = ? AND {marker} IS NOT NULL",
            (device_id,),
        ).fetchone()
    if not row or not row[0]:
        return None
    return _parse_dt(row[0])


def close_bed_event(event_id: int, end_time: str, duration_sec: int) -> None:
    """把一条进行中的区间收口到指定结束时间。"""
    init_db()
    with _connection() as conn, conn:
        conn.execute(
            "UPDATE bed_event SET end_time = ?, duration_sec = ? WHERE id = ?",
            (end_time, duration_sec, event_id),
        )


def query_latest_session(device_id: str) -> dict | None:
    """某设备最近的一段在床状态区间。"""
    init_db()
    with _connection() as conn:
        cursor = conn.execute(
            f"SELECT {_BED_EVENT_SELECT} FROM bed_event "
            "WHERE device_id = ? AND kind = 'BED_SESSION' "
            "ORDER BY datetime(start_time) DESC, id DESC LIMIT 1",
            (device_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        return dict(zip([item[0] for item in cursor.description], row))


def bed_daily_summary(device_id: str, start: str, end: str) -> dict:
    """按时间范围汇总在床时长、离床次数、体动片段与告警数量。

    压力板负责在床状态和告警，加速度板负责体动。同一张床的两块板 ``device_id``
    不同，这里按 :func:`bed_group` 归组：传任意一块板的 ID 都能拿到整床的汇总。
    """
    init_db()
    now = datetime.now(timezone.utc)
    range_start = _parse_dt(start)
    range_end = _parse_dt(end)
    group = bed_group(device_id)
    with _connection() as conn:
        def fetch(kind: str) -> list[dict]:
            where, params = _group_where(group, kind, start, end)
            cursor = conn.execute(
                f"SELECT {_BED_EVENT_SELECT} FROM bed_event WHERE {where} "
                "ORDER BY datetime(start_time)",
                params,
            )
            return _rows_to_dicts(cursor, cursor.fetchall())

        sessions = fetch("BED_SESSION")
        motions = fetch("MOTION_SEGMENT")
        alerts = fetch("ALERT")

    in_bed_sec = 0.0
    in_bed_sessions = 0
    out_of_bed_count = 0
    for session in sessions:
        begun = _parse_dt(session["start_time"])
        # 进行中的区间最多算到当前时刻，不能算到查询范围的终点
        finished = _parse_dt(session["end_time"])
        if finished is None:
            finished = min(now, range_end) if range_end else now
        if begun is None or finished is None:
            continue
        if session["state"] == "OUT_BED":
            if range_start is None or begun >= range_start:
                out_of_bed_count += 1
            continue
        in_bed_sessions += 1
        low = max(begun, range_start) if range_start else begun
        high = min(finished, range_end) if range_end else finished
        if high > low:
            in_bed_sec += (high - low).total_seconds()

    peaks = [item["peak_mg"] for item in motions if item.get("peak_mg") is not None]
    return {
        "device_id": device_id,
        "bed_group": group,
        "start": start,
        "end": end,
        "in_bed_sec": int(in_bed_sec),
        "out_of_bed_count": out_of_bed_count,
        "bed_session_count": in_bed_sessions,
        "motion_segments": len(motions),
        "motion_samples": sum(int(item.get("event_count") or 0) for item in motions),
        "motion_peak_mg": max(peaks) if peaks else None,
        "alert_count": len(alerts),
    }


def env_stats(device_id: str, start: str, end: str) -> dict:
    """环境指标聚合；占位值（-999.0 / -1）不参与统计。"""
    init_db()
    with _connection() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(CASE WHEN temperature > -900 THEN 1 END) AS temp_count,
                AVG(CASE WHEN temperature > -900 THEN temperature END) AS temp_avg,
                MIN(CASE WHEN temperature > -900 THEN temperature END) AS temp_min,
                MAX(CASE WHEN temperature > -900 THEN temperature END) AS temp_max,
                COUNT(CASE WHEN humidity > -900 THEN 1 END) AS humid_count,
                AVG(CASE WHEN humidity > -900 THEN humidity END) AS humid_avg,
                COUNT(CASE WHEN light >= 0 THEN 1 END) AS light_count,
                AVG(CASE WHEN light >= 0 THEN light END) AS light_avg,
                COUNT(CASE WHEN light >= 0 AND light <= 10 THEN 1 END) AS light_dark_count,
                COUNT(CASE WHEN env_status IN (1, 4) THEN 1 END) AS sensor_fault_count,
                COUNT(CASE WHEN env_status IN (2, 3) THEN 1 END) AS env_abnormal_count
              FROM env_readings
             WHERE device_id = ?
               AND COALESCE(event_time, received_at) >= ?
               AND COALESCE(event_time, received_at) < ?
            """,
            (device_id, start, end),
        ).fetchone()
    keys = (
        "total", "temp_count", "temp_avg", "temp_min", "temp_max",
        "humid_count", "humid_avg", "light_count", "light_avg", "light_dark_count",
        "sensor_fault_count", "env_abnormal_count",
    )
    return {key: row[index] for index, key in enumerate(keys)}


def env_points(device_id: str, start: str, end: str) -> list[dict]:
    """按时间顺序返回环境采样点，用于分桶与相关性计算。"""
    init_db()
    with _connection() as conn:
        cursor = conn.execute(
            "SELECT COALESCE(event_time, received_at) AS ts, temperature, humidity, light "
            "FROM env_readings WHERE device_id = ? "
            "AND COALESCE(event_time, received_at) >= ? "
            "AND COALESCE(event_time, received_at) < ? ORDER BY ts",
            (device_id, start, end),
        )
        return _rows_to_dicts(cursor, cursor.fetchall())


def count_marker(device_id: str, marker: str, start: str, end: str) -> int:
    """统计窗口内某类采样帧数，用于计算数据覆盖率。"""
    if marker not in ("bed_state", "motion_state"):
        raise ValueError(f"不支持的标记列: {marker}")
    init_db()
    with _connection() as conn:
        return conn.execute(
            f"SELECT COUNT(*) FROM bed_monitor_readings "
            f"WHERE device_id = ? AND {marker} IS NOT NULL "
            "AND COALESCE(event_time, received_at) >= ? "
            "AND COALESCE(event_time, received_at) < ?",
            (device_id, start, end),
        ).fetchone()[0]


def distinct_bed_dates(group: str) -> list[str]:
    """返回该床出现过在床区间的日期（UTC 截断）集合，用于计算“第 N 晚”。"""
    init_db()
    with _connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT substr(start_time, 1, 10) FROM bed_event "
            "WHERE kind = 'BED_SESSION' AND device_id LIKE ?",
            (f"{group}-%",),
        ).fetchall()
    return sorted(row[0] for row in rows)


def get_report(device_id: str, report_date: str) -> dict | None:
    init_db()
    with _connection() as conn:
        row = conn.execute(
            "SELECT payload, model, created_at FROM bed_report "
            "WHERE device_id = ? AND report_date = ?",
            (device_id, report_date),
        ).fetchone()
    if row is None:
        return None
    return {"payload": json.loads(row[0]), "model": row[1], "created_at": row[2]}


def save_report(device_id: str, report_date: str, payload: dict, model: str) -> None:
    init_db()
    now = _now()
    with _connection() as conn, conn:
        conn.execute(
            "INSERT INTO bed_report (device_id, report_date, payload, model, created_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(device_id, report_date) DO UPDATE SET "
            "payload = excluded.payload, model = excluded.model, created_at = excluded.created_at",
            (device_id, report_date, json.dumps(payload, ensure_ascii=False), model, now),
        )
