# 前端接口文档（/api/v1）

| 项目 | 内容 |
|------|------|
| 文档版本 | v0.3 |
| 编写日期 | 2026-11-26 |
| 编写人 | 成员4（后端） |
| 适用范围 | 网页端查询后端数据、展示实时状态与历史曲线 |
| 实现位置 | `src/backend/routers/api.py` |
| 关联文档 | 《需求规格说明书》v0.3、`document/Known_Issues_V0.1.md` |

---

## 1. 通用约定

- **Base URL**：`http://<后端主机>:8000`，所有接口前缀为 `/api/v1`
- **数据格式**：请求与响应均为 JSON（UTF-8）
- **统一响应体**：

```json
{ "code": 0, "message": "ok", "data": {} }
```

| 字段 | 说明 |
|------|------|
| `code` | `0` 表示成功；失败时等于 HTTP 状态码（400/404/500） |
| `message` | `ok` 或错误说明，可直接展示给用户 |
| `data` | 成功时为业务数据；失败时为 `null` |

- **HTTP 状态码**：成功 200；参数错误 400；资源不存在 404；服务器内部错误 500
- **鉴权**：当前**没有任何鉴权**，请只在局域网内调用
- **时间格式**：所有时间字段为 ISO 8601 带时区文本（如 `2026-11-21T10:00:05+08:00`），前端传 `start`/`end` 时也必须使用该格式
- **在线判定**：超过 **60 秒**无数据即视为离线

## 2. 接口一览

| 方法 | 路径 | 用途 |
|------|------|------|
| GET | `/api/v1/devices` | 设备列表与在线状态 |
| GET | `/api/v1/devices/{device_id}/latest` | 设备最新环境数据与床体数据 |
| GET | `/api/v1/devices/{device_id}/history` | 单指标历史曲线（降采样） |
| GET | `/api/v1/env/comfort` | 环境适宜度判定 |
| GET | `/api/v1/bed/state` | 当前床位状态与最新一帧 |
| GET | `/api/v1/bed/overview` | 首页一屏：床态、环境、告警、在线 |
| GET | `/api/v1/bed/sessions` | 加工后的在床状态区间 |
| GET | `/api/v1/bed/motion` | 合并后的体动片段 |
| GET | `/api/v1/bed/motion/recent` | 近 N 分钟体动分桶（柱状条） |
| GET | `/api/v1/bed/out-of-bed` | 离床记录（起止时刻与时长） |
| GET | `/api/v1/bed/timeline` | 事件时间轴 |
| GET | `/api/v1/bed/alerts` | 加工后的告警区间 |
| GET | `/api/v1/bed/daily` | 按自然日汇总 |
| GET | `/api/v1/bed/report` | 夜间报告：评分、结论、问题清单与证据 |
| GET | `/api/v1/bed/events` | 原始体动上报记录 |
| GET | `/api/v1/devices/{device_id}/quality` | 上报质量：完整率、丢帧、补传、时钟偏移 |
| GET | `/api/v1/tips` | 实时提示（由已上报状态映射，不做阈值判定） |
| GET | `/api/v1/bed/analysis` | 归因分析：跨夜基线、相关性、问题清单（不调用大模型） |

> 规则配置（`/rules`）与控制记录（`/control-records`）接口已从后端移除。需要「实时建议」时使用 `/tips`：它只把固件告警、传感器状态与环境状态码翻译成文案，不含阈值判定与控制记录。

### 时间参数约定

- 所有 `start` / `end` 接受 ISO 8601，**不带时区时按本地时区理解**，返回前统一转成 UTC 比较。
- `/bed/daily` 的 `date` 按本地自然日计算，响应里的 `start` / `end` 回显本地零点边界。
- 两种写法指向同一天时结果完全一致，例如 `date=2026-12-01` 与 `start=2026-12-01T00:00:00&end=2026-12-01T23:59:59`。
- `event_time`、`received_at` 以及所有派生区间时间都以 **UTC** 存储和返回（`+00:00`）。
- 设备从未上报过时，带 `device_id` 的接口统一返回 **404**，不会返回全 0。

---

## 3. 接口详情

### 3.1 获取设备列表

```
GET /api/v1/devices
```

无参数。

**响应 `data`**：数组，每项为：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID，如 `bed-pressure`、`bed-accel`、`env-01` |
| `device_type` | string | `env`（环境）/ `bed`（床体）/ `combined`（两者都有） |
| `online` | boolean | 设备最新**事件时间**是否在 60 秒内 |
| `last_event_at` | string | 设备侧最后一次上报的事件时间（UTC，`...Z`）；缺失时回退接收时间 |
| `last_received_at` | string | 后端最后一次收到该设备消息的时间（UTC） |

> 在线判定用 `last_event_at` 而不是 `last_received_at`：断线期间消息会积压，恢复后集中写入，此时接收时间很新但设备实际早已停止上报。

**示例**

```json
{
  "code": 0,
  "message": "ok",
  "data": [
    {
      "device_id": "bed-pressure",
      "device_type": "bed",
      "online": true,
      "last_event_at": "2026-11-21T12:45:49Z",
      "last_received_at": "2026-11-21T20:45:49.451+08:00"
    },
    {
      "device_id": "bed-accel",
      "device_type": "bed",
      "online": true,
      "last_event_at": "2026-11-21T12:45:49Z",
      "last_received_at": "2026-11-21T20:45:49.960+08:00"
    },
    {
      "device_id": "env-01",
      "device_type": "env",
      "online": false,
      "last_event_at": "2026-11-21T09:40:10Z",
      "last_received_at": "2026-11-21T20:40:10.120+08:00"
    }
  ]
}
```

> 设备清单由实际上报数据派生，不是注册表；从未上报过的设备不会出现。

---

### 3.2 获取设备最新数据

```
GET /api/v1/devices/{device_id}/latest
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | path | 是 | 设备 ID |

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID |
| `online` | boolean | 在线状态（按 `last_event_at` 判定） |
| `last_event_at` | string | 该设备最后一次上报的事件时间（UTC） |
| `last_received_at` | string | 后端最后一次收到该设备消息的时间 |
| `env` | object \| null | 最新环境数据；床体设备为 `null` |
| `env_health` | string \| null | 环境数据可用性：`ok` / `env_abnormal` / `sensor_fault` / `unknown`；床体设备为 `null` |
| `env_status_text` | string \| null | 状态码的中文含义，如「传感器断线」 |
| `bed` | object \| null | 最新床体数据；环境设备为 `null` |

`env` 对象字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID |
| `temperature` | number \| null | 温度（℃）；**读取异常时为占位值 `-999.0`** |
| `humidity` | number \| null | 湿度（%RH）；读取异常时为 `-999.0` |
| `light` | number \| null | 光照（lux）；读取异常时为 `-1` |
| `env_status` | number \| null | 环境节点状态码，见 3.10 |
| `fan_status` | number \| null | 风扇状态：0 关 / 1 开；设备未上报该属性时为 `null` |
| `event_time` | string \| null | 平台事件时间（UTC） |
| `received_at` | string | 后端接收时间（UTC） |

> 本接口返回**原始值**，占位值不会替换。展示前请先看 `env_health` / `env_status`：非 `ok` 时对应数值不可信，应显示“异常”而非数值。

`bed` 对象字段（两台设备共用同一结构，未上报的字段为 `null`）：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID |
| `bed_state` | string \| null | 床位主状态，仅压力板有值 |
| `load_presence` | string \| null | 负载判定，仅压力板有值 |
| `confidence` | string \| null | 置信度，仅压力板有值 |
| `last_event` | string \| null | 最近一次状态事件，仅压力板有值 |
| `alert_type` | string \| null | 当前提示类型，仅压力板有值 |
| `sensor_status` | string \| null | 自检状态，两块板都有 |
| `head_shoulder_raw` | number \| null | 头肩路 ADC 原始码，仅压力板有值 |
| `head_shoulder_net` | number \| null | 头肩路净压，仅压力板有值 |
| `waist_hip_raw` | number \| null | 腰臀路 ADC 原始码，仅压力板有值 |
| `waist_hip_net` | number \| null | 腰臀路净压，仅压力板有值 |
| `total_net_pressure` | number \| null | 两路净压之和，仅压力板有值 |
| `waist_hip_ratio` | number \| null | 腰臀净压占比，0–1，仅压力板有值 |
| `last_event_sec` | number \| null | 最近事件发生在开机后第几秒，仅压力板有值 |
| `run_sec` | number \| null | 开机至今秒数，两块板都有 |
| `accel_x` / `accel_y` / `accel_z` | number \| null | 三轴加速度原始值，仅加速度板有值 |
| `motion_peak_mg` | number \| null | 近 10 秒运动峰值，单位 0.001g，仅加速度板有值 |
| `motion_state` | string \| null | `STILL` / `MOVING`，仅加速度板有值 |
| `motion_count_10s` | number \| null | 近 10 秒体动次数，仅加速度板有值 |
| `event_time` | string \| null | 平台事件时间，已统一为 UTC 的 ISO 8601 |
| `received_at` | string | 后端接收时间（UTC） |

**错误**：设备在两张表中都没有数据时返回 404。

```json
{ "code": 404, "message": "设备 unknown 无上报数据", "data": null }
```

---

### 3.3 获取历史曲线

```
GET /api/v1/devices/{device_id}/history
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | path | 是 | 设备 ID |
| `metric` | query | 是 | 指标名，见下方白名单 |
| `start` | query | 否 | 起始时间，ISO 8601 |
| `end` | query | 否 | 结束时间，ISO 8601 |
| `points` | query | 否 | 降采样点数，2–1000，默认 200 |

**`metric` 白名单**：

| metric | 单位 | 说明 |
|---|---|---|
| `temperature` | ℃ | 温度 |
| `humidity` | %RH | 湿度 |
| `light` | lux | 光照 |
| `env_status` | 无 | 环境节点状态 |
| `accel_x` / `accel_y` / `accel_z` | 无 | 三轴加速度 |
| `motion_peak_mg` | 0.001g | 近 10 秒运动峰值 |
| `motion_count_10s` | 次 | 近 10 秒体动次数 |
| `head_shoulder_raw` / `head_shoulder_net` | 码 | 头肩路原始码 / 净压 |
| `waist_hip_raw` / `waist_hip_net` | 码 | 腰臀路原始码 / 净压 |
| `total_net_pressure` | 码 | 两路净压之和 |
| `waist_hip_ratio` | 无 | 腰臀净压占比，0–1 |
| `run_sec` | 秒 | 开机至今秒数 |
| `last_event_sec` | 秒 | 最近事件发生在开机后第几秒 |

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID |
| `metric` | string | 指标名 |
| `unit` | string \| null | 单位，无单位时为 `null` |
| `count` | number | 原始数据点总数（降采样前） |
| `points` | array | 降采样后的点，`[{ "time": "...", "value": 26.5 }]` |

- `points` 超过 `points` 参数时按分桶均值降采样；点数不足时原样返回。
- 环境三指标（`temperature` / `humidity` / `light`）已自动剔除占位值（`-999.0` / `-1`），`count` 与曲线都不包含异常帧。
- 设备存在但该指标无有效数据时返回 200 + `count: 0`；设备从未上报返回 404。
- `metric` 非法、时间格式错误、`start` 晚于 `end` 均返回 400。

**示例**

```
GET /api/v1/devices/env-01/history?metric=temperature&start=2026-11-21T00:00:00%2B08:00&points=3
```

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "device_id": "env-01",
    "metric": "temperature",
    "unit": "℃",
    "count": 10,
    "points": [
      { "time": "2026-11-21T10:00:00+08:00", "value": 26.0 },
      { "time": "2026-11-21T10:00:03+08:00", "value": 29.0 },
      { "time": "2026-11-21T10:00:06+08:00", "value": 32.5 }
    ]
  }
}
```

> 注意：URL 中的 `+` 会被解析成空格，时间里的 `+08:00` 需编码为 `%2B08:00`；也可以直接使用 `Z` 结尾的 UTC 时间。

---

### 3.4 获取床位状态

```
GET /api/v1/bed/state
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 否 | 不传时分别取压力板、加速度板各自最新一帧 |

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID，缺省时取压力板设备 |
| `bed_state` | string \| null | 压力板上报的床位主状态原值：`OUT_BED` / `IN_BED_UNKNOWN` / `LYING` / `SITTING` / `UNKNOWN` |
| `online` | boolean | **床态来源是否在线**：有压力板数据时取压力板在线状态，否则退回加速度板 |
| `pressure_online` | boolean | 压力板是否在线（床态的来源） |
| `accel_online` | boolean | 加速度板是否在线 |
| `last_event_at` | string | 两侧中较新的事件时间（UTC） |
| `last_received_at` | string | 两侧中较新的后端接收时间 |
| `pressure` | object \| null | 压力板最新一帧，无数据时为 `null` |
| `accel` | object \| null | 加速度板最新一帧，无数据时为 `null` |
| `current_session` | object \| null | 最近一段状态区间；字段为 `start_time`、`state`、`duration_sec`、`stale` |
| `pending` | object \| null | 尚未成型的候选状态；字段为 `state`、`since`、`elapsed_sec`、`required_sec`、`confirm_at` |

> `online` 不再取两侧最大值：压力板断线时即使加速度板还在上报，`online` 也是 `false`，否则会出现“设备在线但床态冻结”的误导。需要分别判断时看 `pressure_online` / `accel_online`。

`current_session.stale` 为 `true` 表示压力板已静默、该区间尚未被后台收口，此时 `duration_sec` 冻结在最后一帧，不再按当前时间累加；约 15 秒后后台会把该区间正式关闭，`current_session` 随之变为 `null`。

`pending` 只在“最新原始 `bed_state` 与已确认的 `current_session.state` 不一致”时出现，是**读接口临时计算**的结果，不会写入 `bed_event`。`elapsed_sec ≥ required_sec` 表示门槛已满足、等待下一轮派生落库；如果候选随后被判定为抖动，该字段会在下一次查询时自然消失。

`pressure` 与 `accel` 的字段与 3.2 的 `bed` 对象一致，各自只填充本设备的字段，另一侧字段为 `null`。

**示例**

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "device_id": "bed-pressure",
    "bed_state": "IN_BED_UNKNOWN",
    "online": true,
    "last_event_at": "2026-11-24T13:10:14Z",
    "last_received_at": "2026-11-24T21:04:29.053+08:00",
    "pressure": {
      "device_id": "bed-pressure",
      "bed_state": "IN_BED_UNKNOWN",
      "load_presence": "PRESENT",
      "confidence": "MEDIUM",
      "last_event": "BED_IN",
      "alert_type": "NONE",
      "sensor_status": "OK",
      "head_shoulder_raw": 962,
      "head_shoulder_net": 810,
      "total_net_pressure": 810,
      "waist_hip_ratio": 0.0,
      "run_sec": 412,
      "event_time": "2026-11-24T10:10:10+00:00",
      "received_at": "2026-11-24T21:04:28.999+08:00"
    },
    "accel": {
      "device_id": "bed-accel",
      "sensor_status": "OK",
      "accel_x": 4120,
      "accel_y": -2380,
      "accel_z": 1640,
      "motion_peak_mg": 168,
      "motion_state": "MOVING",
      "motion_count_10s": 2,
      "run_sec": 417,
      "event_time": "2026-11-24T10:10:14+00:00",
      "received_at": "2026-11-24T21:04:29.053+08:00"
    }
  }
}
```

**错误**：两台设备都没有数据时返回 404。

> 说明：两台设备每 2 秒各自上报，周期不同步。当前实现各取最新一帧返回，不做时间窗合并；某一侧没有数据就是 `null`，前端需分别判空。

---

### 3.5 获取体动事件列表

```
GET /api/v1/bed/events
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 否 | 不传时查全部设备 |
| `start` | query | 否 | 起始时间，ISO 8601 |
| `end` | query | 否 | 结束时间，ISO 8601 |
| `limit` | query | 否 | 返回条数，1–500，默认 50 |
| `offset` | query | 否 | ≥0，默认 0；配合 `total` 翻页 |

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `total` | number | 符合条件的总条数 |
| `items` | array | 事件列表，按时间倒序 |

`items` 单项字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID |
| `motion_state` | string | 固定为 `MOVING` |
| `motion_count_10s` | number \| null | 近 10 秒体动次数 |
| `motion_peak_mg` | number \| null | 近 10 秒运动峰值，单位 0.001g |
| `event_time` | string \| null | 平台事件时间（UTC） |
| `received_at` | string | 后端接收时间（UTC） |

**示例**

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "total": 1,
    "items": [
      {
        "id": 1,
        "device_id": "bed-accel",
        "motion_state": "MOVING",
        "motion_count_10s": 2,
        "motion_peak_mg": 168,
        "event_time": "2026-11-24T10:10:14+00:00",
        "received_at": "2026-11-24T21:04:29.053+08:00"
      }
    ]
  }
}
```

> 当前事件按单条 `motion_state = MOVING` 的上报记录返回，同一段持续运动会生成多条；需要"一次完整动作"请使用 3.7 的 `/bed/motion`。

---

### 3.6 获取在床状态区间

```
GET /api/v1/bed/sessions
```

由原始 `bed_state` 加工：进入在床需持续 5 秒、离床需持续 10 秒、在床内状态切换需持续 5 秒；超过 60 秒无数据会在最后一个采样点截断。

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 否 | 不传时查全部设备 |
| `start` / `end` | query | 否 | ISO 8601 时间范围 |
| `limit` | query | 否 | 1–1000，默认 200 |
| `offset` | query | 否 | ≥0，默认 0；配合 `total` 翻页 |

**响应 `data`**：`total`（匹配区间总数）、`in_bed_sec`（**全量**在床秒数，不受 `limit` 影响）、`items`（按开始时间倒序）。

`items` 单项字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID |
| `start_time` | string | 区间开始 |
| `end_time` | string \| null | 区间结束；`null` 表示仍在进行 |
| `duration_sec` | number | 区间时长（秒）；进行中的按当前时间实时计算 |
| `state` | string | `OUT_BED` / `LYING` / `SITTING` / `IN_BED_UNKNOWN` / `UNKNOWN` |

> `in_bed_sec` 与 `/bed/daily` 同口径：所有非 `OUT_BED` 区间时长之和，进行中的区间算到当前时刻。它是对查询范围内的**全部**区间求和，即使 `items` 被 `limit` 截断也不受影响。离床次数 = `OUT_BED` 区间数量。

---

### 3.7 获取体动片段

```
GET /api/v1/bed/motion
```

相邻 `MOVING` 采样间隔 ≤5 秒会合并为一次动作。

参数同 3.6。**响应 `data`**：`total`、`motion_peak_mg`（查询范围内**全量**最大峰值，不受 `limit` 影响）、`items`。

`items` 单项字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID |
| `start_time` / `end_time` | string \| null | 片段起止，`end_time` 为 `null` 表示仍在进行 |
| `duration_sec` | number | 片段时长（秒） |
| `peak_mg` | number \| null | 片段内运动峰值，单位 0.001g |
| `event_count` | number | 片段包含的 MOVING 采样条数 |

---

### 3.8 按自然日汇总

```
GET /api/v1/bed/daily
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 是 | 床体设备 ID，压力板或加速度板都可以 |
| `date` | query | 否 | `YYYY-MM-DD`，缺省今天（本地时区） |

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 请求时传入的设备 ID |
| `bed_group` | string | 汇总所覆盖的设备组，如 `bed` |
| `in_bed_sec` | number | 当天在床总秒数，已扣除离床区间 |
| `out_of_bed_count` | number | 当天 `OUT_BED` 区间数量 |
| `bed_session_count` | number | 当天非离床状态区间数量 |
| `motion_segments` | number | 体动片段数量 |
| `motion_samples` | number | 体动片段包含的 MOVING 采样条数 |
| `motion_peak_mg` | number \| null | 当天运动峰值 |
| `alert_count` | number | 告警区间数量 |

> 压力板提供状态与告警，加速度板提供体动。同一张床的两块板按 `device_id` 后缀归为一组（`bed-pressure` / `bed-accel` → `bed`），因此传任意一块板的 ID 都会返回整床汇总。没有已知后缀的 ID 自成一组。多床部署时每张床的 `device_id` 需使用不同前缀。

---

### 3.9 获取告警区间

```
GET /api/v1/bed/alerts
```

由压力板的 `alert_type` 加工：`alert_type` 非 `NONE` 时开启区间，`sensor_status` 非 `OK` 且无显式告警类型时记为 `SENSOR_FAULT`；相同原因间隔 ≤10 秒合并为一段。

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 否 | 不传时查全部设备 |
| `start` / `end` | query | 否 | ISO 8601 时间范围 |
| `limit` | query | 否 | 1–1000，默认 200 |
| `offset` | query | 否 | ≥0，默认 0 |

**响应 `data`**：`total`、`items`（按开始时间倒序）。

`items` 单项字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID |
| `start_time` | string | 区间开始 |
| `end_time` | string \| null | 区间结束；`null` 表示仍在进行 |
| `duration_sec` | number | 区间时长（秒），进行中的按当前时间计算 |
| `reason` | string | `LONG_STILL` / `LONG_SITTING` / `OUT_BED_TIMEOUT` / `SENSOR_FAULT` |

> 告警判定阈值在设备固件，后端只负责记录与合并区间。

---

### 3.10 环境适宜度判定

```
GET /api/v1/env/comfort
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 是 | 环境设备 ID |

判定阈值：室温 18–26 ℃ 适宜、26–27 ℃ 略热、>27 ℃ 偏热；湿度 40–60 %RH；光照 ≤10 lux 为暗。本版本只采集温度、湿度、光照三项，不含 CO₂。

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `level` | string | 舒适度结论：`good` / `warn` / `bad` / `unknown` |
| `health` | string | 数据可用性：`ok` / `env_abnormal` / `sensor_fault` / `unknown` |
| `status` | number \| null | 原始 `env_status` 状态码 |
| `status_text` | string | 状态码中文：正常 / 读取失败 / 超范围 / 跳变 / 传感器断线 |
| `affected_sensors` | array | 受影响的传感器，如 `["SHT30（温湿度）"]` |
| `summary` | string | 一句话结论，如「现在可以睡」或「传感器故障：…本帧数据不可信」 |
| `items` | array | 三项判定（温度、湿度、光照），每项含 `key`、`label`、`value`、`unit`、`status`、`text`、`ideal` |
| `issues` | array | 不合格项的可读描述，全部合格时为空数组 |
| `unavailable` | array | 本帧不可用的通道名，如 `["室温"]` |
| `fan_status` | number \| null | 风扇状态：0 关 / 1 开；未上报时为 `null` |
| `online` | boolean | 该帧是否在 60 秒内 |
| `event_time` / `received_at` | string \| null | 判定所依据的数据时间 |

**状态码与展示语义**：

| `env_status` | `health` | 含义 | 结论 `level` |
|---|---|---|---|
| 0 | `ok` | 正常，按数值判定舒适度 | 按阈值给出 |
| 1 | `sensor_fault` | 读取失败（瞬时） | `bad` |
| 2 / 3 | `env_abnormal` | 超范围 / 跳变，传感器未坏但数据不可信 | 至少 `warn` |
| 4 | `sensor_fault` | 连续失败，传感器断线 | `bad` |
| 缺失 | `unknown` | 无状态码 | `unknown` |

`items[].status` 取值：`good` / `warn` / `bad` / `unknown`，另加 `invalid` 表示该通道本帧为占位值、不参与判定。占位值（温度/湿度 `-999.0`、光照 `-1`）不会参与阈值判断，也不会出现在 `issues` 中。

---

### 3.11 首页看板

```
GET /api/v1/bed/overview
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 否 | 床体设备 ID，缺省取最近上报的床体设备 |
| `env_device_id` | query | 否 | 环境设备 ID，缺省取最近上报的环境设备 |

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` / `bed_group` | string | 实际查询的床体设备与设备组 |
| `bed.state` | string \| null | 压力板上报的原始床态 |
| `bed.confirmed_state` | string \| null | 防抖确认后的稳定状态，无有效区间时为 `null` |
| `bed.start_time` | string \| null | 当前区间开始时刻 |
| `bed.duration_sec` | number \| null | 当前状态已持续秒数 |
| `bed.stale` | boolean | `true` 表示压力板已静默，`duration_sec` 冻结在最后一帧 |
| `bed.pending` | object \| null | 尚未成型的候选状态，字段同 `/bed/state` |
| `env` | object \| null | 环境设备最新帧 + `comfort`（结构同 3.10），无环境设备时为 `null` |
| `alert.active` | boolean | 当前是否有生效告警（压力板离线时恒为 `false`） |
| `alert.reason` / `alert.start_time` / `alert.duration_sec` | — | 最近一条告警的原因、开始时间与持续时长 |
| `online` | boolean | 床态来源是否在线：有压力板数据时取压力板，否则取加速度板 |
| `pressure_online` / `accel_online` | boolean | 两块板各自的在线状态 |
| `last_event_at` / `last_received_at` | string | 床体最后事件时间与接收时间 |

> 这个接口只用于「一屏概览」，不返回压力板与加速度板的完整原始帧；需要逐字段值请调用 `/bed/state` 或 `/devices/{id}/latest`。

---

### 3.12 事件时间轴

```
GET /api/v1/bed/timeline
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 否 | 床体设备 ID，缺省查全部 |
| `start` / `end` | query | 否 | 缺省为最近 24 小时 |
| `limit` | query | 否 | 最多返回最近多少条，1–1000，默认 200 |

**响应 `data`**：`total`（范围内事件总数）、`start`、`end`、`items`（按时间**正序**）。

`items` 单项字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `BED_IN`（上床/在床状态变化）/ `BED_OUT`（离床）/ `MOTION`（体动片段）/ `ALERT`（告警） |
| `time` | string | 事件开始时刻 |
| `end_time` | string \| null | 结束时刻，`null` 表示仍在进行 |
| `duration_sec` | number | 持续秒数，进行中的算到当前 |
| `device_id` | string | 来源设备 |
| `state` | string \| null | 仅 `BED_IN` / `BED_OUT` 有值 |
| `peak_mg` / `event_count` | number \| null | 仅 `MOTION` 有值 |
| `reason` | string \| null | 仅 `ALERT` 有值 |

> `limit` 截断时保留**最近**的 N 条，`total` 仍是范围内的全量条数，可据此提示“仅显示最近 N 条”。

---

### 3.13 离床记录

```
GET /api/v1/bed/out-of-bed
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 否 | 床体设备 ID，缺省查全部 |
| `start` / `end` | query | 否 | 缺省为最近 24 小时 |
| `limit` / `offset` | query | 否 | 默认 200 / 0 |

**响应 `data`**：`total`、`items`（按离床时刻正序）。

| 字段 | 类型 | 说明 |
|------|------|------|
| `left_at` | string | 离床时刻 |
| `returned_at` | string \| null | 回床时刻；尚未回床为 `null` |
| `duration_sec` | number | 离床时长，未回床的算到当前 |
| `ongoing` | boolean | 是否仍未回床 |
| `device_id` | string | 来源设备 |

> 配对时会跨过 `end` 边界查找回床记录，因此 23:58 离床、次日 00:05 回床能正确配上。

---

### 3.14 近 N 分钟体动分桶

```
GET /api/v1/bed/motion/recent
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 否 | 床体设备 ID，缺省查全部 |
| `minutes` | query | 否 | 回看分钟数，1–1440，默认 10 |
| `bucket_sec` | query | 否 | 分桶粒度（秒），10–3600，默认 60 |

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `total_segments` | number | 窗口内体动片段总数 |
| `per_minute` | number | 平均每分钟片段数，保留两位 |
| `buckets` | array | 定长分桶，**空桶也返回**，`count` 为 0 |

`buckets` 单项：`time`（桶起点）、`count`（片段数）、`peak_mg`（该桶最大峰值，无则 `null`）。桶数量 = `minutes×60 / bucket_sec` 向下取整 + 1，前端可直接渲染柱状条。

---

### 3.15 夜间环境报告

```
GET /api/v1/bed/report
```

| 参数 | 位置 | 必填 | 说明 |
|------|------|------|------|
| `device_id` | query | 是 | 床体设备 ID，压力板或加速度板均可（后端按设备组归并） |
| `date` | query | 否 | 报告日期 `YYYY-MM-DD`，指**醒来那天**，缺省为今天；最多可传明天，表示今晚正在进行的那一晚（此时 `partial=true`） |
| `env_device_id` | query | 否 | 环境设备 ID，缺省自动选择最近上报的一台 |
| `refresh` | query | 否 | `true` 时忽略缓存重新生成，默认 `false` |

**统计窗口**：`date` 前一日 **18:00** 至当日 **08:00**（本地时区），换算成 UTC 返回。

**响应 `data` 主要字段**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `report_date` | string | 回显报告日期 |
| `night_index` | number | 这是该设备的第几晚（按有数据的夜晚累计） |
| `window` | object | 实际统计窗口 `{start, end}`（UTC） |
| `partial` | boolean | `true` 表示本晚尚未结束，数据仍在累积 |
| `score` | number \| null | 环境评分 0–100；覆盖率 <0.5 或在床 <30 分钟时为 `null` |
| `headline` | string | 一句话结论 |
| `narrative` | string | 概述，150 字以内 |
| `issues` | array | 问题清单，见下表 |
| `evidence` | array | 证据条目 `E-xx`，与 `issues[*].evidence` 对应 |
| `metrics` | object | 在床时长、离床次数、体动、室温、光照、告警等计算值 |
| `baseline` | object | 前 7 晚均值 `{nights, in_bed_sec, out_of_bed_count, motion_per_hour}` |
| `compare` | object | 与基线的差值 `{in_bed_sec_delta, out_of_bed_count_delta, motion_ratio}` |
| `correlation` | object | 30 分钟分桶相关系数 `{temperature_motion, light_motion}`，样本不足为 `null` |
| `data_quality` | object | `{coverage, sensors, level}`，`level` 为 `ok` / `low` / `insufficient` |
| `generated_by` | string | `ai` 表示大模型参与撰写，`rules` 表示规则文案 |
| `model` | string | `ai` 模式为模型名，`rules` 模式为 `rules` |
| `ai_error` | string \| null | 降级原因；未配置密钥时提示 `未配置 GLM_API_KEY` |
| `cached` | boolean | 是否命中缓存 |
| `generated_at` | string | 生成时间（UTC） |
| `online` | boolean | 床体当前是否在线 |

`issues` 单项：

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | string | 编号 `P-01`…`P-06` |
| `title` | string | 问题标题 |
| `window` | object \| null | 关联时间段，无明确时段时为 `null` |
| `detail` | string | 原因分析 |
| `suggestion` | string | 改善建议 |
| `confidence` | number | 置信度 0–1，受数据覆盖率影响 |
| `evidence` | string | 关联的证据编号，如 `E-TEMP` |

**降级规则**：模型返回中出现事实里没有的数字，或出现血氧、心率、睡眠分期等本项目没有的指标时，该段文案作废，`generated_by` 回退为 `rules`，`ai_error` 给出原因。主模型返回 429 限流时按 `GLM_MODEL` → `glm-4-flash` → `glm-4.5-flash` 顺序换用，`model` 返回实际调用的模型名。问题清单始终由后端生成（编号、标题、证据一一对应），模型只写 `headline` 与 `narrative`。接口始终返回 200，不会因模型故障报错。

**缓存**：同一设备同一 `date` 的结果存在 `bed_report` 表，重复请求直接命中，需要重新生成时传 `refresh=true`。三种情况不会复用缓存：当晚尚未结束（`partial=true`，避免第二天早上仍返回半截数据）、请求显式传了另一台 `env_device_id`、以及结果是 `generated_by=rules` 且已超过 10 分钟（那次降级可能只是模型限流，留出重试机会）。

**错误**：`date` 格式非法或晚于明天返回 **400**；设备从未上报返回 **404**；该晚没有任何读数返回 **404** `该日期还没有数据`（例如设备是昨晚之后才上线的）。

示例：

```http
GET /api/v1/bed/report?device_id=6af2f0d1cbb0cf6bb9962729_bed-pressure
```

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "report_date": "2026-12-01",
    "night_index": 3,
    "partial": false,
    "score": 78,
    "headline": "夜间室温偏高。",
    "narrative": "在床 7 小时 50 分，离床 1 次，体动 14 段（约 1.8 次/小时），室温均值 25.0 ℃（24.0–27.9 ℃）。环境评分 78 分。",
    "issues": [
      {
        "id": "P-01",
        "title": "夜间室温偏高",
        "window": { "start": "2026-11-30T14:30:00.000+00:00", "end": "2026-11-30T18:00:00.000+00:00" },
        "detail": "夜间室温最高 27.9 ℃，均值 25.0 ℃。",
        "confidence": 0.65,
        "evidence": "E-TEMP",
        "suggestion": "睡前把室温降到 26 ℃ 以下。"
      }
    ],
    "generated_by": "rules",
    "model": "rules",
    "ai_error": "未配置 GLM_API_KEY",
    "cached": false
  }
}
```

---

### 3.16 上报质量统计

```
GET /api/v1/devices/{device_id}/quality?start=&end=
```

| 参数 | 必填 | 说明 |
|------|------|------|
| `device_id` | 是 | 路径参数，任意上报过数据的设备 |
| `start` / `end` | 否 | ISO 8601；缺省最近 24 小时；**窗口上限 7 天**，超出返回 400 |

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `window` | object | 实际统计窗口 `{start, end, seconds}`，时间为 UTC |
| `source` | string | `bed`（床体两表）或 `env`（环境表） |
| `period_sec` | number | 标称上报周期：床体 2 秒，环境 30 秒 |
| `frames` | number | 窗口内实际帧数 |
| `expected_frames` | number | 理论帧数 = 窗口秒数 ÷ 标称周期 |
| `completeness` | number \| null | 实际 ÷ 理论，上限 1.0；窗口为 0 时返回 `null` |
| `gap_count` | number | 相邻两帧间隔超过 2 个标称周期的次数 |
| `max_gap_sec` | number | 最长相邻间隔（秒） |
| `late_frames` | number | 后端接收时间比设备事件时间晚 30 秒以上的帧数（补传） |
| `missing_event_time` | number | 未携带 `event_time`、只能用接收时间兜底的帧数 |
| `clock_offset_sec` | number \| null | 接收时间与事件时间差值的中位数（秒）；正常接近 0，负数表示设备时钟偏快 |

**示例**：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "device_id": "6af2f0d1cbb0cf6bb9962729_bed-pressure",
    "window": { "start": "2026-11-30T16:00:00.000+00:00", "end": "2026-12-01T16:00:00.000+00:00", "seconds": 86400 },
    "source": "bed",
    "period_sec": 2.0,
    "frames": 3826,
    "expected_frames": 43200,
    "completeness": 0.089,
    "gap_count": 3,
    "max_gap_sec": 10207.0,
    "late_frames": 0,
    "missing_event_time": 0,
    "clock_offset_sec": -0.66
  }
}
```

> 口径提示：`completeness` 是「窗口覆盖率」，不是「通信成功率」。设备中途才开机也会偏低，判断链路质量应结合 `gap_count` 与 `max_gap_sec`。

---

### 3.17 实时提示

```
GET /api/v1/tips?device_id=&env_device_id=
```

| 参数 | 必填 | 说明 |
|------|------|------|
| `device_id` | 否 | 床体设备 ID，缺省取最近上报的床体设备 |
| `env_device_id` | 否 | 环境设备 ID，缺省取最近上报的环境设备 |

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `generated_at` | string | 生成时间（UTC） |
| `tips` | array | 提示列表，按严重程度从高到低，至少一条 |
| `tips[].level` | string | `good` / `warn` / `bad` / `unknown` |
| `tips[].code` | string | 提示码：`BED_OFFLINE`、`ENV_OFFLINE`、`SENSOR_FAULT`、`ENV_SENSOR_FAULT`、`ENV_ABNORMAL`、`COMFORT`、`OK`、`NO_DATA`，或固件告警原值 |
| `tips[].title` | string | 标题，可直接作为列表项主文案 |
| `tips[].detail` | string | 说明，包含设备 ID、状态码或具体建议 |
| `tips[].source` | string | `device` / `firmware` / `env` / `system` |

**示例**：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "generated_at": "2026-12-14T10:44:55+00:00",
    "tips": [
      {
        "level": "warn",
        "code": "BED_OFFLINE",
        "title": "床体设备离线",
        "detail": "已超过 60 秒没有上报，实时值不可信",
        "source": "device"
      },
      {
        "level": "bad",
        "code": "COMFORT",
        "title": "环境建议",
        "detail": "现在不建议就睡：室温 28.6 ℃ 偏热（建议 18–26 ℃）",
        "source": "env"
      }
    ]
  }
}
```

> 该接口 **不做阈值判定**：所有内容都来自固件已上报的 `alert_type` / `sensor_status`、环境节点的 `env_status`，以及 `/env/comfort` 的同款判定结果。因此不会出现「后端认为温度过高」这类新增判定，提示范围受设备上报内容限制。

---

### 3.18 归因分析

```
GET /api/v1/bed/analysis?device_id=&date=&env_device_id=
```

| 参数 | 必填 | 说明 |
|------|------|------|
| `device_id` | 是 | 床体设备 ID，传压力板或加速度板均可 |
| `date` | 否 | `YYYY-MM-DD`（醒来那天），缺省今天；不能晚于明天 |
| `env_device_id` | 否 | 环境设备 ID，缺省自动选择最近上报的一台 |

**与 `/bed/report` 的关系**：字段同源（同一套事实计算），但**不调用大模型**——没有 `headline`、`narrative`、`generated_by`。因此响应为毫秒级，适合趋势页反复加载，也不会消耗模型额度。

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `report_date` / `night_index` / `window` / `partial` | — | 与夜间报告一致 |
| `score` | number \| null | 覆盖率不足 50% 时为 `null` |
| `metrics` | object | 与 `/bed/report` 的 `metrics` 相同（`in_bed_text`、`out_of_bed_count` 等） |
| `baseline` | object | 前 7 晚基线 `{nights, in_bed_sec, out_of_bed_count, motion_per_hour}`；`nights=0` 表示还没有可比夜晚 |
| `compare` | object | 与基线的差值：`in_bed_sec_delta`、`out_of_bed_count_delta`、`motion_ratio` |
| `correlation.temperature_motion` | number \| null | 30 分钟分桶的温度 × 体动皮尔逊系数 |
| `correlation.light_motion` | number \| null | 30 分钟分桶的光照 × 体动皮尔逊系数 |
| `issues` | array | 问题清单，字段与 `/bed/report` 的 `issues` 完全一致 |
| `data_quality` | object | `{coverage, sensors, level}` |
| `hot_window` | object | 可选，高温时段，本地时钟 `HH:MM`（非 ISO） |

> 相关系数为 `null` 表示**样本不足**（覆盖率低或分桶内点太少），前端应展示「样本不足」，不要当成 0 或「无相关性」。

---

### 3.19 体动次数分日统计

```
GET /api/v1/bed/motion/daily?device_id=&start=&end=
```

| 参数 | 必填 | 说明 |
|------|------|------|
| `device_id` | 否 | 床体设备 ID，传压力板或加速度板均可（后端按 `bed_group` 归组）；缺省统计全部床 |
| `start` | 否 | 起始时间 ISO 8601 |
| `end` | 否 | 结束时间 ISO 8601 |

**口径**：一次体动 = 一个 `MOTION_SEGMENT` 片段（相邻 MOVING 帧间隔 ≤5 秒合并为一次），**不是**原始 MOVING 上报条数。按片段**开始时间**归属本地自然日，跨零点的片段算在开始那天。

**响应 `data`**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `total` | number | 区间内体动总次数 |
| `items` | array | 按日期升序，只包含有体动的日期 |
| `items[].date` | string | 本地自然日 `YYYY-MM-DD` |
| `items[].count` | number | 当天体动次数 |

**示例**：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "total": 4,
    "items": [
      { "date": "2026-12-14", "count": 4 }
    ]
  }
}
```

> 与 `/bed/events` 的区别：`/bed/events` 返回原始 MOVING 记录（一次体动可能对应几十条），适合做实时流水；统计“几次”必须用本接口。某天没有体动时该日期不会出现在 `items` 里，前端补 0 展示。

---

## 4. 错误响应参考

```json
{ "code": 400, "message": "不支持的 metric: co2，可选: ...", "data": null }
{ "code": 400, "message": "参数校验失败: query.metric Field required", "data": null }
{ "code": 404, "message": "设备 unknown 不存在或从未上报", "data": null }
{ "code": 404, "message": "无床体数据", "data": null }
{ "code": 500, "message": "服务器内部错误", "data": null }
```

| 状态码 | 典型场景 |
|---|---|
| 400 | 缺少必填参数、`metric` 非法、时间格式错误、`start > end`、`points`/`limit`/`offset` 越界 |
| 404 | 设备从未上报（所有带 `device_id` 的接口）、该设备无床体数据、路径不存在 |
| 500 | 后端未捕获异常（详情只写后端日志） |

---

## 5. 前端联调注意事项

1. **CORS 已启用**：后端已挂载 `CORSMiddleware`，默认允许所有来源（`CORS_ORIGINS=*`），生产环境应通过环境变量收窄为具体域名，例如 `CORS_ORIGINS=http://localhost:5173,http://192.168.1.10:5173`。前端也可以继续用代理，两种方式不冲突。
2. **Vite 代理示例**（可选）：

```js
// vite.config.js
export default {
  server: {
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', changeOrigin: true },
    },
  },
}
```

3. **轮询建议**：首页 3–5 秒刷新一次；历史曲线按需加载，不要每次轮询都拉全量。
4. **空数据处理**：`latest` 会 404；`history` 返回空数组；`events` 返回 `total: 0`。三种情况请分别展示"无数据/未上报"，不要显示 0 值或旧值。
5. **离线展示**：`online=false` 时必须显式提示离线，不要继续展示旧的实时值（对应 FR-13、NFR-07）。
6. **字段可空**：传感器某个属性未上报时对应字段为 `null`，渲染前需判空。
7. **两台设备**：`/bed/state` 的 `pressure` 与 `accel` 可能一侧为 `null`，表示该设备当前没有数据；不要把 `null` 当成 0。
8. **状态映射**：`bed_state` 返回固件原值（`IN_BED_UNKNOWN` 等），中文展示由前端自行映射。
9. **派生数据更新节奏**：`/bed/sessions`、`/bed/motion`、`/bed/daily` 来自后台加工，默认每 15 秒刷新一次；`end_time` 为 `null` 表示该区间仍在进行，前端可按当前时间实时累加展示。
10. **字段白名单**：列表项只返回文档中列出的字段，数据库内部列（自增 `id`、`rule_version`、`derived_at`）不会出现在响应里；新增内部字段不会改变前端契约。

---

## 6. 文档变更记录

| 版本 | 日期 | 变更 |
|------|------|------|
| v0.1 | 2026-11-21 | 首版；覆盖 5 个查询接口，移除规则与控制记录接口 |
| v0.2 | 2026-11-24 | 适配 `BedMonitor` 双设备模型：新增压力板字段与 `motion_peak_mg`，`/bed/state` 改为返回 `bedState` 原值及 `pressure` / `accel` 两块，体动事件改为 `MOVING`（文件名仍为 V0.1） |
| v0.3 | 2026-11-26 | 新增 `/bed/sessions`、`/bed/motion`、`/bed/daily`；`/bed/state` 增加 `current_session` 与 `pending`；补充派生规则与更新节奏说明 |
| v0.4 | 2026-12-01 | 前端联调修复：启用 CORS（`CORS_ORIGINS`）；`online` 改用设备事件时间，`last_seen_at` 拆为 `last_event_at` / `last_received_at`；所有列表项改为字段白名单，不再返回内部列 |
| v0.5 | 2026-12-01 | `/bed/sessions` 的 `duration_sec` 改为 `in_bed_sec`（全量、排除离床）；`/bed/motion` 的 `motion_peak_mg` 改为全量峰值；`/bed/daily` 改为按设备组汇总并新增 `bed_group` |
| v0.6 | 2026-12-01 | 新增 `/bed/alerts`；列表接口支持 `offset`；未知设备统一返回 404；时间参数与存储时间统一为 UTC，`date` 与 `start/end` 口径一致；`/bed/events` 不再返回内部 `id` |
| v0.7 | 2026-12-01 | 新增 5 个业务接口：`/env/comfort`（BF-10）、`/bed/overview`（BF-14）、`/bed/timeline`（BF-16）、`/bed/out-of-bed`（BF-04）、`/bed/motion/recent`（BF-02） |
| v0.8 | 2026-12-01 | `online` 改为按床态来源（压力板）判定，新增 `pressure_online` / `accel_online`；`current_session` 与 `bed` 新增 `stale`；静默设备的进行中区间由后台自动收口，不再出现无限增长的时长 |
| v0.9 | 2026-12-01 | 环境节点占位值处理：历史曲线剔除 `-999.0` / `-1`；`/env/comfort` 按 `env_status` 区分「环境数据异常（2/3）」与「传感器故障（1/4）」，新增 `health`、`status_text`、`affected_sensors`、`unavailable`，通道状态新增 `invalid`；`latest` 新增 `env_health` / `env_status_text` |
| v0.10 | 2026-12-01 | `env_readings` 增加 `fan_status` 列（旧库自动迁移，历史行为 `NULL`）；`latest`、`/env/comfort`、`bed/overview` 的 `env` 均返回 `fan_status`，未知属性的警告随之消除 |
| v0.11 | 2026-12-08 | `/bed/report` 缓存判定收紧：`partial` 结果不缓存、降级为规则文案时缓存 10 分钟后自动重试、显式传入不同 `env_device_id` 会重算；模型调用改为单模型 15 秒超时、整链 28 秒预算 |
| v0.12 | 2026-12-14 | 新增 `/devices/{device_id}/quality`（完整率、丢帧、补传、时钟偏移）与 `/tips`（实时提示，仅文案映射不做阈值判定） |
| v0.13 | 2026-12-14 | 新增 `/bed/analysis`（归因分析：基线、相关性、问题清单，不调用大模型）；`/tips` 的文案不再拼接设备 ID |
| v0.14 | 2026-12-14 | 新增 `/bed/motion/daily`（按自然日统计体动**次数**：一次体动 = 一个 MOVING 片段，按片段开始时间归属日期） |
| v0.15 | 2026-12-14 | 移除 CO₂：`/env/comfort` 的 `items` 由四项改为三项（温度、湿度、光照），不再返回 `co2` 占位项 |
| v0.11 | 2026-12-01 | 新增 `/bed/report` 夜间环境报告：评分、一句话结论、概述、问题清单（`P-01`–`P-06`）与证据链（`E-xx`）；指标与评分由后端计算，措辞可由 GLM 生成，模型输出不合规时自动降级为 `generated_by=rules`；结果按设备与日期缓存 |
