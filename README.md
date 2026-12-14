# BearPi 睡眠环境调节与卧床行为监测系统

> 基于 **BearPi-HM Nano + 华为云 IoTDA + FastAPI + SQLite** 的环境与卧床行为监测原型。
> 当前处于设备联调与需求收敛阶段，本说明以后端实际代码为准。

![Python](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.163+-009688?logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-WAL-003B57?logo=sqlite&logoColor=white)
![IoTDA](https://img.shields.io/badge/Huawei_Cloud-IoTDA-C7161E?logo=huawei&logoColor=white)

---

## 项目简介

系统由环境节点、压力板、加速度板、华为云 IoTDA 和后端服务组成：

- **环境节点（EnvService）**：采集温度、湿度、光照和环境状态。
- **压力板（bed-pressure）**：采集床位状态、负载判定、置信度、两路压力与状态事件。
- **加速度板（bed-accel）**：采集三轴加速度、运动状态、近 10 秒体动次数和运动峰值。
- **后端服务**：通过 AMQP 主动消费 IoTDA 属性上报，写入 SQLite，并向网页提供查询接口。
- **网页端**：展示设备在线状态、最新数据、历史曲线、卧床状态和体动记录。

本项目是环境与行为的记录展示原型，**不提供医疗诊断、睡眠分期或睡眠质量医学评分**。

## 系统架构

```mermaid
flowchart TD
    Env["环境节点<br/>EnvService"]
    Pressure["压力板<br/>bed-pressure"]
    Accel["加速度板<br/>bed-accel"]
    IoTDA["华为云 IoTDA"]
    Backend["FastAPI 后端<br/>消费、解析、查询"]
    DB[("SQLite / WAL<br/>data/iot.db")]
    Web["网页端"]

    Env -->|"MQTT 属性上报"| IoTDA
    Pressure -->|"MQTT 属性上报"| IoTDA
    Accel -->|"MQTT 属性上报"| IoTDA
    IoTDA -->|"AMQP / TLS :5671<br/>后端主动订阅"| Backend
    Backend --> DB
    Backend -->|"HTTP /api/v1/*"| Web
```

另有备用入口 `POST /iot/callback`，当前仅校验签名并打印日志，**不会写入数据库**。

## 当前能力

| 模块 | 状态 | 说明 |
|------|------|------|
| AMQP 消费 | 已实现 | 自动重连，退避间隔 1–15 秒；消息处理失败不中断消费循环 |
| 数据入库 | 已实现 | 按服务写入两张宽表，自动建库建表；按 `device_id + event_time` 幂等去重，类型转换失败写 `NULL`；未知服务、未映射属性、转换失败三类问题各只告警一次，不随上报频率刷屏 |
| 设备发现 | 已实现 | 从真实上报中的 `device_id` 自动派生设备清单，无独立设备注册表 |
| 在线状态 | 已实现 | 按设备**事件时间**判断，超过 60 秒判为离线；同时返回后端接收时间 |
| 查询接口 | 已实现 | 设备、最新数据、历史、适宜度、卧床状态、看板、状态区间、体动片段、体动次数分日统计、体动分桶、离床记录、时间轴、告警、日报、夜间报告、归因分析、原始体动记录、数据完整性、实时提示，共 19 个 GET 接口 |
| 归因分析 | 已实现 | `/bed/analysis` 复用夜间报告的事实计算，返回跨夜基线、温度/光照与体动的相关系数、问题清单与覆盖率，**不调用大模型**，供趋势页展示 |
| 数据完整性 | 已实现 | `/devices/{id}/quality` 按标称周期统计完整率、丢帧次数、补传帧与时钟偏移，把「接得全不全、时间准不准」变成可查指标 |
| 实时提示 | 已实现 | `/tips` 只把固件 `alert_type`、`sensor_status`、环境 `env_status` 与适宜度判定翻译成文案，不在后端重新判定阈值，也不做前端本地规则推断 |
| 环境适宜度 | 已实现 | `/env/comfort` 按温 18–26 ℃、湿 40–60 %RH、光 ≤10 lux 逐项判定；占位值（`-999.0` / `-1`）不参与计算，按 `env_status` 区分「环境数据异常（2/3）」与「传感器故障（1/4）」；历史曲线自动剔除占位值 |
| 异常响应 | 已实现 | 统一 `{code, message, data}`，参数错误 400、不存在 404、服务器错误 500 |
| 真实在床判断 | 已实现（初版） | `bed_state` 直接取压力板上报的 `bedState`，不再用在线状态近似 |
| 状态加工 | 已实现 | 后台每 15 秒把原始读数加工为 `bed_event`：状态区间（5s 进床 / 10s 离床防抖）、体动片段（5s 合并）、告警区间（10s 合并），超过 60 秒断档自动截断；设备静默超过 60 秒时，进行中的区间自动收口到最后一帧，不会出现「离床 N 小时」的假时长。加工按水位增量续跑，只读取新增读数并把状态机序列化保存，耗时与历史数据量无关；首次启动、规则版本变化或检测到早于水位的乱序补传时，自动对该设备做一次全量重建 |
| 体动片段 | 已实现 | `/bed/motion` 返回合并后的动作片段；`/bed/motion/daily` 按自然日返回体动**次数**（相邻间隔 ≤5 秒的 MOVING 算一次）；`/bed/events` 仍保留原始 MOVING 记录 |
| 夜间报告 | 已实现 | `/bed/report` 输出评分、一句话结论、概述、问题清单（P-01–P-06）与证据链（E-xx）。指标、评分、问题全部由后端确定性计算，大模型只写结论与概述；未配置 `GLM_API_KEY`、调用失败或输出出现臆造指标时，自动降级为规则文案（`generated_by=rules`），接口始终可用；主模型被限流（429）或超时时，按 `GLM_MODEL` → `GLM_FALLBACK_MODELS` 的顺序自动换用（默认免费 flash 系列，可配置付费模型兜底）；单模型 15 秒超时、整段调用 28 秒总时限，超出即降级为规则文案，保证接口能在前端超时前返回。结果按设备与日期缓存，但当晚未结束（`partial=true`）的结果不写入缓存；限流降级得到的规则文案只缓存 10 分钟以便稍后重试；显式传入不同的 `env_device_id` 会触发重算。每天 08:10 之后由后台线程为每张床预生成当晚报告并写缓存，白天打开报告页直接命中缓存，不再受当时模型是否可用影响 |
| 传感器故障 | 已接入字段 | `sensorStatus` 已入库；压力板可能为 `ADC_FAULT`，加速度板当前恒为 `OK` |
| 风扇闭环 | 未提供 | 当前无命令下发、规则引擎、控制记录或风扇接口 |

## 快速开始

### 1. 环境要求

- Python **3.14+**
- [uv](https://docs.astral.sh/uv/)
- 如需连接真实 IoTDA，还需有效的 AMQP 接入凭证

`python-qpid-proton` 固定为 **0.39.0**，以使用 Windows 预编译 wheel，避免本地 MSVC 编译依赖。

### 2. 安装与配置

```powershell
# 安装依赖
uv sync

# 创建本地配置
Copy-Item .env.example .env
```

编辑 `.env`，填入 IoTDA 应用侧接入凭证。若只启动查询 API，可暂不填写；缺少 AMQP 必填配置时，服务会告警并跳过订阅。

### 3. 启动服务

```powershell
uv run fastapi dev src/backend/main.py
```

启动后访问：

- Swagger UI：<http://127.0.0.1:8000/docs>
- OpenAPI JSON：<http://127.0.0.1:8000/openapi.json>

仅运行 AMQP 消费者：

```powershell
uv run python -m backend.amqp
```

全量重建派生区间（规则调整或手工改库后使用）：

```powershell
uv run python -m backend.derive
```

启动时数据库会自动迁移到最新结构（`PRAGMA user_version` 驱动，已是最新则跳过），并对每台床体设备做一次全量派生以建立增量状态；之后每轮只加工新增读数。

## 配置项

配置优先级：**系统环境变量 > `.env`**。

| 环境变量 | 必填 | 默认值 | 用途 |
|----------|------|--------|------|
| `AMQP_HOST` | 连接云端时必填 | 无 | IoTDA 实例 AMQP 接入域名 |
| `AMQP_PORT` | 否 | `5671` | AMQP 端口 |
| `AMQP_ACCESS_KEY` | 连接云端时必填 | 无 | IoTDA 应用侧接入凭证 AccessKey |
| `AMQP_ACCESS_CODE` | 连接云端时必填 | 无 | IoTDA 应用侧接入凭证 AccessCode |
| `AMQP_QUEUE` | 否 | `DefaultQueue` | AMQP 订阅队列名 |
| `AMQP_INSTANCE_ID` | 多实例时填写 | 空 | 标准版同 Region 多实例 ID |
| `SQLITE_PATH` | 否 | `data/iot.db` | SQLite 文件路径，支持绝对路径和 `~` |
| `DERIVE_INTERVAL_SEC` | 否 | `15` | 后台把原始读数加工为 `bed_event` 的间隔秒数 |
| `CORS_ORIGINS` | 否 | `*` | 允许跨域的前端来源，多个用英文逗号分隔 |
| `LOG_LEVEL` | 否 | `INFO` | 日志级别；默认只输出异常与状态变化，联调逐条上报明细时设为 `DEBUG` |
| `GLM_API_KEY` | 夜间报告接入大模型时填写 | 空 | 智谱开放平台密钥，留空时报告使用规则文案 |
| `GLM_MODEL` | 否 | `glm-4-flash` | 报告使用的首选模型名 |
| `GLM_FALLBACK_MODELS` | 否 | `glm-4-flash,glm-4.5-flash` | 备用模型，英文逗号分隔；付费模型放在最后，免费模型不可用时才计费 |
| `GLM_BASE_URL` | 否 | `https://open.bigmodel.cn/api/paas/v4` | 兼容 OpenAI 协议的接口地址 |
| `REPORT_PREGEN_HOUR` | 否 | `8` | 每天该点（08:10）之后预生成前一晚报告并缓存，白天请求不再实时调模型 |
| `REPORT_PREGEN_INTERVAL_SEC` | 否 | `300` | 预生成任务的检查间隔秒数 |

> AccessKey / AccessCode 不是 IAM 的 AK/SK。凭证类型错误通常会导致 `amqp:unauthorized-access`。

## 设备上报协议

设备 ID 使用 IoTDA 消息中的真实值，不在后端硬编码。同一类设备共用对应宽表，通过 `device_id` 区分。

### EnvService

| 上报属性 | 入库字段 | 类型/含义 |
|----------|----------|-----------|
| `temperature` | `temperature` | 温度，℃ |
| `humidity` | `humidity` | 相对湿度，%RH |
| `light` | `light` | 光照，lux |
| `env_status` | `env_status` | 环境节点状态码，具体枚举待设备侧确认 |

### BedMonitor（压力板 + 加速度板）

两台设备共用服务标识 `BedMonitor`，通过 `device_id` 区分；属性在平台侧只建一份，设备只上报自己那部分，缺失字段写 `NULL`，不视为异常。

**压力板 `bed-pressure`（14 项）**

| 上报属性 | 入库字段 | 类型/含义 |
|----------|----------|-----------|
| `bedState` | `bed_state` | 床位主状态：`OUT_BED` / `IN_BED_UNKNOWN` / `LYING` / `SITTING` / `UNKNOWN` |
| `loadPresence` | `load_presence` | 负载判定：`PRESENT` / `UNCERTAIN` / `ABSENT` |
| `confidence` | `confidence` | 置信度：`HIGH` / `MEDIUM` / `LOW` |
| `lastEvent` | `last_event` | 最近事件：`BED_IN` / `BED_OUT` / `SIT_UP` / `LIE_DOWN` / `NONE` |
| `alertType` | `alert_type` | 提示类型：`LONG_STILL` / `LONG_SITTING` / `OUT_BED_TIMEOUT` / `SENSOR_FAULT` / `NONE` |
| `sensorStatus` | `sensor_status` | 自检状态：`OK` / `ADC_FAULT` |
| `headShoulderRaw` | `head_shoulder_raw` | 头肩路 ADC 原始码，未减基线 |
| `headShoulderNet` | `head_shoulder_net` | 头肩路净压，负数截零 |
| `waistHipRaw` | `waist_hip_raw` | 腰臀路 ADC 原始码，单路阶段恒为 0 |
| `waistHipNet` | `waist_hip_net` | 腰臀路净压，单路阶段恒为 0 |
| `totalNetPressure` | `total_net_pressure` | 两路净压之和 |
| `waistHipRatio` | `waist_hip_ratio` | 腰臀净压占总净压的比例，0–1 |
| `lastEventSec` | `last_event_sec` | 最近事件发生在开机后第几秒 |
| `runSec` | `run_sec` | 开机至今秒数，用于判活 |

**加速度板 `bed-accel`（8 项）**

| 上报属性 | 入库字段 | 类型/含义 |
|----------|----------|-----------|
| `accelX` / `accelY` / `accelZ` | `accel_x` / `accel_y` / `accel_z` | 三轴加速度原始值，2048 码约 1g |
| `motionPeakMg` | `motion_peak_mg` | 近 10 秒三轴合成运动峰值，单位 0.001g |
| `motionState` | `motion_state` | 运动状态：`STILL` / `MOVING` |
| `motionCount10s` | `motion_count_10s` | 近 10 秒进入体动的次数，上限 500 |
| `sensorStatus` | `sensor_status` | 当前恒为 `OK` |
| `runSec` | `run_sec` | 开机至今秒数，用于判活 |

两条公共时间字段：

- `event_time`：优先使用服务或消息中的平台事件时间；IoTDA 的 `yyyyMMddTHHmmssZ` 会统一转成 **UTC** 的 ISO 8601（毫秒精度），缺失时使用后端当前时间。统一 UTC 加固定精度，字符串顺序等于时间顺序，按时间排序可以直接走索引。
- `received_at`：后端接收入库时生成（UTC），用于展示入库时刻；**在线判定不采用它**，而用 `event_time`，避免断线积压后集中补传时全部显示在线。

字段映射集中在 `src/backend/storage.py` 的 `SERVICE_TABLES`。新增属性时还需同步数据库列和接口文档，不能只修改设备上报代码。

## 前端查询接口

统一前缀：`/api/v1`。

| 方法 | 路径 | 主要参数 | 用途 |
|------|------|----------|------|
| GET | `/devices` | 无 | 设备列表、类型、在线状态和最后上报时间 |
| GET | `/devices/{device_id}/latest` | 路径设备 ID | 最新环境与床体数据；无另一类数据时对应字段为 `null` |
| GET | `/devices/{device_id}/history` | `metric` 必填；`start`、`end`、`points` 可选 | 单指标历史曲线，默认最多返回 200 个降采样点 |
| GET | `/env/comfort` | `device_id` 必填 | 环境适宜度：温/湿/光逐项判定 + 一句结论 |
| GET | `/bed/state` | `device_id` 可选 | `bed_state` 原值 + 两板最新帧 + 当前状态区间 + 候选状态 |
| GET | `/bed/overview` | `device_id`、`env_device_id` 可选 | 首页一屏：床态与时长、环境与适宜度、当前告警、在线状态 |
| GET | `/bed/sessions` | `device_id`、`start`、`end`、`limit`、`offset` 可选 | 加工后的在床状态区间（含 OUT_BED）；`in_bed_sec` 为全量在床时长 |
| GET | `/bed/motion` | `device_id`、`start`、`end`、`limit`、`offset` 可选 | 合并后的体动片段，含全量峰值与采样条数 |
| GET | `/bed/motion/daily` | `device_id`、`start`、`end` 可选 | 按自然日统计的体动次数（一次体动 = 一个 MOVING 片段） |
| GET | `/bed/motion/recent` | `device_id`、`minutes`、`bucket_sec` 可选 | 近 N 分钟体动分桶，含空桶，直接画柱状条 |
| GET | `/bed/out-of-bed` | `device_id`、`start`、`end`、`limit`、`offset` 可选 | 每次离床的起止时刻、时长与是否仍未回床 |
| GET | `/bed/timeline` | `device_id`、`start`、`end`、`limit` 可选 | 上下床、体动、告警合并成一条按时间排序的事件线 |
| GET | `/bed/alerts` | `device_id`、`start`、`end`、`limit`、`offset` 可选 | 合并后的告警区间，含原因与持续时长 |
| GET | `/bed/daily` | `device_id` 必填；`date` 可选 | 按自然日汇总整床（压力板 + 加速度板同组） |
| GET | `/bed/report` | `device_id` 必填；`date`、`env_device_id`、`refresh` 可选 | 夜间报告：评分、结论、问题清单与证据；接大模型时由模型撰写措辞。结果按（设备, 日期）缓存，`refresh=true` 强制重算，当晚未结束的 `partial` 结果不缓存 |
| GET | `/bed/events` | `device_id`、`start`、`end`、`limit` 可选 | 原始 `motionState = MOVING` 上报记录，默认最多 50 条 |
| GET | `/devices/{device_id}/quality` | `start`、`end` 可选 | 上报质量：完整率、丢帧、补传帧与时钟偏移，缺省最近 24 小时 |
| GET | `/tips` | `device_id`、`env_device_id` 可选 | 实时提示：把固件告警、传感器状态、环境状态码翻译成可读建议，不做阈值判定 |
| GET | `/bed/analysis` | `device_id` 必填；`date`、`env_device_id` 可选 | 归因分析：跨夜基线、相关性、问题清单与覆盖率，只统计不调模型 |

历史指标白名单：

```text
temperature · humidity · light · env_status
accel_x · accel_y · accel_z · motion_peak_mg · motion_count_10s
head_shoulder_raw · head_shoulder_net · waist_hip_raw · waist_hip_net
total_net_pressure · waist_hip_ratio · run_sec · last_event_sec
```

示例：

```http
GET /api/v1/devices/env-01/history?metric=temperature&points=200
```

成功响应：

```json
{
  "code": 0,
  "message": "ok",
  "data": {}
}
```

错误响应中的 `code` 等于 HTTP 状态码，`data` 为 `null`。详细字段、空值规则和请求示例见[前端接口文档](document/API_Reference_V0.1.md)。

## 项目结构

```text
项目根/
├── document/                         # 接口与方案文档
│   ├── API_Reference_V0.1.md
│   ├── 前端接口变更说明_V1.0.md
│   ├── 前端AI报告接口说明_V1.0.md
│   ├── 系统方案设计_后端部分_V0.1.md
│   └── Code_Changes_V0.1.md
├── src/backend/
│   ├── main.py                       # FastAPI 入口、路由与统一异常处理
│   ├── amqp.py                       # AMQP 消费、消息解析与自动重连
│   ├── derive.py                     # 原始读数加工：状态区间、体动片段、告警区间
│   ├── storage.py                    # SQLite 表结构、入库与查询函数
│   ├── report.py                     # 夜间报告：事实计算、评分、问题与证据、大模型措辞与降级
│   └── routers/
│       ├── api.py                    # /api/v1 前端查询接口
│       └── iot.py                    # /iot/callback 备用签名校验入口
├── data/iot.db                       # 运行时数据库（不提交 Git）
├── .env.example                      # 配置模板
├── pyproject.toml                    # Python 与依赖配置
└── uv.lock                           # 锁定依赖版本
```

## 文档导航

| 文档 | 用途 |
|------|------|
| [前端接口文档](document/API_Reference_V0.1.md) | 查询接口的字段、参数、示例及前端接入注意事项 |
| [前端接口变更说明](document/前端接口变更说明_V1.0.md) | 给前端的迁移清单：破坏性变更、语义变化、新增接口与联调检查项 |
| [前端 AI 报告接入说明](document/前端AI报告接口说明_V1.0.md) | `/bed/report` 的字段、界面映射、状态处理、参考代码与验收清单 |
| [系统方案设计（后端部分）](document/系统方案设计_后端部分_V0.1.md) | 架构与模块划分、选型论证、接口与协议设计、创新点，可直接用于报告 |
| [代码变更记录](document/Code_Changes_V0.1.md) | 风扇相关脚手架移除范围及当前实现边界 |

## 联调排查

| 现象 | 优先检查 |
|------|----------|
| 启动时提示跳过 AMQP 订阅 | `.env` 是否存在，`AMQP_HOST / ACCESS_KEY / ACCESS_CODE` 是否完整 |
| 首次启动日志出现「迁移」「全量重建」 | 正常，仅升级后第一次启动出现；之后转为增量加工，不会每天重跑 |
| 报 `amqp:unauthorized-access` | 是否误用 IAM AK/SK；多实例是否缺少 `AMQP_INSTANCE_ID` |
| 设备列表为空 | 设备清单来自成功入库的读数，确认已收到并保存真实上报 |
| 有消费日志但数据库无记录 | 检查 service 和属性名是否匹配 `SERVICE_TABLES`，查看「未知服务 / 未映射属性」告警（同类问题只提示一次） |
| 看不到每一帧的上报明细 | 默认 INFO 只输出异常与状态变化，需要逐条明细时设 `LOG_LEVEL=DEBUG` 后重启 |
| 夜间报告一直是规则文案 | 查看日志里是否有 429 限流告警（会自动换用备用模型，可稍后加 `refresh=true` 重试）；未配置 `GLM_API_KEY` 时属预期行为 |
| 床体数据为空 | 平台服务标识需为 `BedMonitor`，属性名与协议表逐字一致；旧名 `BedService` 已不再入库 |
| 静置床体被显示为离线 | 两台设备是否按 2 秒周期上报；超过 60 秒无新数据会判离线 |
| 时间范围查询漏数据 | 确认真实 `event_time` 是带时区的 ISO 8601，而不是未转换的 Unix 时间戳 |
| 前端浏览器跨域失败 | 后端已启用 CORS，默认允许所有来源；若已设置 `CORS_ORIGINS`，确认前端地址在其中 |
| 设备显示在线但实际早已断电 | 在线判定用 `last_event_at`（设备事件时间），若设备时间不准需先校时 |

## 安全说明

- `.env`、数据库和虚拟环境已加入 `.gitignore`，真实凭证不得提交仓库。
- `/api/v1/*` 当前没有鉴权；CORS 默认 `*`，生产部署应通过 `CORS_ORIGINS` 收窄来源。
- 回调 Token 当前仍在源码中配置，备用接口生产化前需改为环境变量并完善 payload。
- AMQP 当前使用 `ANONYMOUS_PEER`，与官方示例一致；生产部署应改为证书校验并配置 CA。
- 凭证泄露后应立即在 IoTDA 控制台删除并重新生成。

## 下一步

1. 获取两台设备的真实 ID、上报样例、状态枚举和时间格式。
2. 为床体增加周期心跳，完成静置、体动、断网和传感器异常联调。
3. 接入第二路压力传感器，补全 `LYING` / `SITTING` 判断，并为两台设备增加时间窗合并。
4. 按真实上报复测状态区间与体动片段阈值（5s / 10s / 5s），确认与本项目判定规则一致。
5. 由全组确认是否重新实施完整风扇闭环，再同步需求、硬件和后端开发。
