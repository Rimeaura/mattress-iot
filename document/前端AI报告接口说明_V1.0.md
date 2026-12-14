# 夜间 AI 报告接口 · 前端接入说明 V1.0

> 面向前端：把这个接口渲染成「昨晚睡眠环境报告」页面（日期 + 第 N 晚 + 环境评分 + 一句话结论 + 概述 + 四张指标卡 + 问题清单）。
> 字段级定义以 [API_Reference_V0.1.md](API_Reference_V0.1.md) 3.15 为准，本文件只讲**怎么接、怎么显示**。

---

## 1 接口

```http
GET /api/v1/bed/report?device_id={床体设备ID}&date={YYYY-MM-DD}&env_device_id={环境设备ID}&refresh={true|false}
```

| 参数 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `device_id` | 是 | — | 床体设备 ID，压力板或加速度板都行（后端按设备组自动合并） |
| `date` | 否 | 今天 | 报告日期，指**醒来那天**。查"昨晚"传今天；查"今晚进行中"传明天 |
| `env_device_id` | 否 | 自动 | 环境设备 ID。只有一台时不用传 |
| `refresh` | 否 | `false` | `true` 强制重新生成（会重新调用大模型） |

时间窗口固定为 `date` 前一日 18:00 → 当日 08:00（本地时区）。响应里 `window` 是换算后的 UTC。

**耗时**：缓存命中约 0.05 s；首次生成一般 3–8 s。主模型无响应时会先等 15 s 再自动切换备用模型（实测一次约 20 s）；后端对整个调用链设了 28 s 总时限，超出即降级为规则文案并照常返回。前端超时建议设 **40 s**，不要用默认的 5 s。

> 后端每天 08:10 之后会后台预生成前一晚的报告，因此**白天打开报告页通常直接返回 `cached=true`、耗时几十毫秒**，看不到“生成中”属正常现象；只有当天尚未预生成、或显式传 `refresh=true` 时才走实时调用。

---

## 2 响应结构

```text
data
├── report_date        报告日期
├── night_index        第几晚
├── window             统计窗口 {start, end}（UTC）
├── partial            当晚是否还没结束
├── score              环境评分 0–100，可能为 null
├── headline           一句话结论
├── narrative          概述段落
├── issues[]           问题清单
├── evidence[]         证据条目
├── metrics            指标明细
├── baseline           前 7 晚基线
├── compare            与基线的对比
├── correlation        相关系数
├── data_quality       数据质量 {coverage, sensors, level}
├── generated_by       ai / rules
├── model              实际调用的模型名
├── ai_error           降级原因，正常为 null
├── cached             是否命中缓存
├── generated_at       生成时间（UTC）
└── online             床体当前是否在线
```

### 2.1 顶层字段

| 字段 | 类型 | 可否为 null | 说明 |
|---|---|---|---|
| `report_date` | string | 否 | `YYYY-MM-DD` |
| `night_index` | number | 否 | 该设备有数据的第几晚，用于"第 N 晚"角标 |
| `window` | object | 否 | `start` / `end`，UTC ISO 8601 |
| `partial` | boolean | 否 | `true` = 当晚未结束，建议标题旁标注"数据仍在累积" |
| `score` | number | **是** | 覆盖率 <50% 或在床 <30 分钟时为 `null`，此时不要显示 0 |
| `headline` | string | 否 | 一句话结论，≤20 字 |
| `narrative` | string | 否 | 概述，≤150 字，无换行 |
| `generated_by` | string | 否 | `ai`（模型写文案）/ `rules`（规则文案） |
| `model` | string | 否 | `ai` 时为模型名（如 `glm-4-flash`），`rules` 时为 `rules` |
| `ai_error` | string | **是** | 降级原因，仅调试用，**不要展示给最终用户** |
| `cached` | boolean | 否 | 命中缓存 |
| `online` | boolean | 否 | 床体是否在线（60 s 内无上报为 `false`） |

### 2.2 指标卡 `metrics`

| 字段 | 类型 | 用途 |
|---|---|---|
| `in_bed_sec` | number | 在床时长（秒） |
| `in_bed_text` | string | 已格式化，如 `7 小时 50 分`，**优先用它** |
| `out_of_bed_count` | number | 离床次数 |
| `out_of_bed_sec` | number | 离床累计秒数 |
| `motion_segments` | number | 体动片段数 |
| `motion_per_hour` | number \| null | 体动频次（次/小时），在床为 0 时是 `null` |
| `motion_peak_mg` | number \| null | 整晚运动峰值（0.001g） |
| `longest_still_sec` | number | 最长静止时长（秒） |
| `temperature` | object | `{avg, min, max}`，单位 ℃，**三项都可能为 null** |
| `humidity_avg` | number \| null | 平均湿度 %RH |
| `light_avg` | number \| null | 平均照度 lux |
| `light_dark_ratio` | number \| null | 暗环境占比 0–1 |
| `alerts` | array | `[{reason, count, duration_sec}]`，无告警为空数组 |
| `sensor_fault_count` | number \| null | 环境传感器故障次数 |
| `env_abnormal_count` | number \| null | 环境数据异常次数 |
| `score` | number \| null | 与顶层 `score` 相同 |
| `score_breakdown` | array | `[{item, penalty}]`，扣分明细，适合做评分旁的 tooltip |

### 2.3 基线 `baseline` 与对比 `compare`

```json
"baseline": { "nights": 0, "in_bed_sec": null, "out_of_bed_count": null, "motion_per_hour": null },
"compare":  { "in_bed_sec_delta": null, "out_of_bed_count_delta": null, "motion_ratio": null }
```

- `baseline.nights` = 用了几晚的历史数据；**为 0 时三个对比值全是 `null`，指标卡不要显示"较基线"**（新设备第一晚必然如此）。
- `in_bed_sec_delta`：秒，正数表示比平时更长。
- `out_of_bed_count_delta`：次，正数表示比平时更多。
- `motion_ratio`：倍数，`1.8` 表示体动是平期的 1.8 倍。
- **温度没有基线**（基线只算时长、离床、体动三项），第四张卡不要写"较基线"，改成显示 `min–max` 区间。

### 2.4 问题清单 `issues[]`

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | string | `P-01`…`P-06`，编号固定，可直接做锚点 |
| `title` | string | 标题，由后端生成，不会变 |
| `window` | object \| null | 关联时段（UTC）；无明确时段时为 `null`，此时不要显示时间标签 |
| `detail` | string | 原因分析，含具体数字 |
| `suggestion` | string | 改善建议 |
| `confidence` | number | 0–1，建议显示成"置信度 65%"或星级 |
| `evidence` | string | 关联证据编号，如 `E-TEMP`，可用于"查看证据"跳转 |

编号含义：`P-01` 温度、`P-02` 体动偏多、`P-03` 离床偏多、`P-04` 光照、`P-05` 设备告警、`P-06` 数据覆盖。某晚无对应问题时该条**不会出现**，不要按编号占位。

### 2.5 证据 `evidence[]`

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | string | `E-TEMP` / `E-MOTION` / `E-OUT` / `E-LIGHT` / `E-ALERT` / `E-DATA` |
| `metric` | string | 指标名 |
| `window` | object \| null | 证据对应时段 |
| `summary` | string | 一句话摘要，可直接展示 |
| `values` | object | 原始数值，结构随 `metric` 变化 |

证据是给"问题清单点开看依据"用的，不展开也可以。

---

## 3 真实响应示例

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "report_date": "2026-12-02",
    "night_index": 1,
    "window": { "start": "2026-12-01T10:00:00.000+00:00", "end": "2026-12-01T12:34:13.807+00:00" },
    "partial": true,
    "score": null,
    "headline": "夜间睡眠片段化，数据质量不足",
    "narrative": "在床 10 分，离床 5 次，体动 18 段（约 100.6 次/小时），室温均值 27.3 ℃（26.3–28.2 ℃），暗环境占比 2%。数据不足，暂不评分。本晚尚未结束，数据仍在累积。",
    "metrics": {
      "in_bed_sec": 644,
      "in_bed_text": "10 分",
      "out_of_bed_count": 5,
      "out_of_bed_sec": 3512,
      "motion_segments": 18,
      "motion_per_hour": 100.6,
      "motion_peak_mg": 10957,
      "longest_still_sec": 197,
      "temperature": { "avg": 27.3, "min": 26.3, "max": 28.2 },
      "humidity_avg": 51.3,
      "light_avg": 277.7,
      "light_dark_ratio": 0.02,
      "alerts": [],
      "score": null,
      "score_breakdown": []
    },
    "baseline": { "nights": 0, "in_bed_sec": null, "out_of_bed_count": null, "motion_per_hour": null },
    "compare": { "in_bed_sec_delta": null, "out_of_bed_count_delta": null, "motion_ratio": null },
    "issues": [
      {
        "id": "P-01",
        "title": "夜间室温偏高",
        "window": { "start": "2026-12-01T11:51:23.000+00:00", "end": "2026-12-01T12:33:53.000+00:00" },
        "detail": "夜间室温最高 28.2 ℃，均值 27.3 ℃，超过 27 ℃ 的时段为 19:51–20:33。",
        "confidence": 0.65,
        "evidence": "E-TEMP",
        "suggestion": "睡前把室温降到 26 ℃ 以下，或提前 30 分钟开风扇/空调。"
      }
    ],
    "evidence": [
      {
        "id": "E-TEMP",
        "metric": "temperature",
        "window": { "start": "2026-12-01T11:51:23.000+00:00", "end": "2026-12-01T12:33:53.000+00:00" },
        "summary": "均值 27.3 ℃，最低 26.3 ℃，最高 28.2 ℃",
        "values": { "avg": 27.3, "min": 26.3, "max": 28.2, "correlation_with_motion": null }
      }
    ],
    "data_quality": { "coverage": 0.37, "sensors": { "bed": 0.37, "accel": 0.52, "env": 0.37 }, "level": "insufficient" },
    "generated_by": "ai",
    "model": "glm-4-flash",
    "ai_error": null,
    "cached": true,
    "generated_at": "2026-12-01T12:34:15.610+00:00",
    "online": true
  }
}
```

> 注意这份是"才上线几小时"的真实数据：`score` 为 `null`、`baseline.nights` 为 0、`partial` 为 `true`，正好覆盖三种降级显示场景。

---

## 4 界面映射

| 界面元素 | 取值 | 备注 |
|---|---|---|
| 标题「睡前环境报告」 | 固定文案 | — |
| 日期 | `report_date` 格式化成 `12月2日` | 本地日期，不需要转时区 |
| 第 N 晚 | `night_index` | 角标，`第 1 晚` |
| 环境评分 | `score` | `null` → 显示"数据不足，暂不评分" |
| 一句话结论 | `headline` | 直接展示 |
| 概述段落 | `narrative` | 直接展示 |
| 卡 1 在床时长 | `metrics.in_bed_text` | 副文本用 `compare.in_bed_sec_delta` 换算成"较平时 +40 分" |
| 卡 2 离床次数 | `metrics.out_of_bed_count` + `次` | 副文本 `compare.out_of_bed_count_delta` |
| 卡 3 体动频次 | `metrics.motion_per_hour` + `次/小时` | 副文本 `compare.motion_ratio` 倍 |
| 卡 4 室温均值 | `metrics.temperature.avg` + `℃` | 副文本用 `min–max`，**不用基线** |
| 问题清单 | `issues[]` | 每条：编号 + 标题 + 时段 + 分析 + 建议 + 置信度 |
| 证据附录（可选） | `evidence[]` | 按 `issues[].evidence` 关联 |
| 数据质量角标（可选） | `data_quality.level` | `ok` 绿 / `low` 黄 / `insufficient` 灰 |

---

## 5 状态处理矩阵

| 场景 | 判断 | 怎么显示 |
|---|---|---|
| 正常出分 | `score !== null` | 正常渲染 |
| 数据不足 | `score === null` | 评分位显示"数据不足，暂不评分"，其余照常；`issues` 一般只剩 `P-06` |
| 当晚未结束 | `partial === true` | 标题旁加"数据仍在累积"，不要显示"昨晚报告" |
| 规则文案 | `generated_by === "rules"` | 正常显示，不必区分；**不要**展示 `ai_error` |
| 新设备 | `baseline.nights === 0` | 指标卡不显示"较基线"，避免出现 `null` 或 0 |
| 无数据 | HTTP 404 `该日期还没有数据` | 空状态："该晚没有采集到数据" |
| 参数错 | HTTP 400 | 检查 `date` 格式，最多只能传明天 |
| 加载慢 | 无响应 <30 s | 显示骨架屏 + "正在生成分析"，不要并发重试（免费模型并发只有 1–2 路，重试会撞 429） |

---

## 6 参考实现

```js
// 60 行以内的最小接入示例，框架无关
const BASE = '/api/v1'

export async function fetchReport({ deviceId, date, envDeviceId, refresh = false }) {
  const params = new URLSearchParams({ device_id: deviceId })
  if (date) params.set('date', date)
  if (envDeviceId) params.set('env_device_id', envDeviceId)
  if (refresh) params.set('refresh', 'true')

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 30000)
  try {
    const res = await fetch(`${BASE}/bed/report?${params}`, { signal: controller.signal })
    const body = await res.json().catch(() => ({}))
    if (body.code !== 0) {
      // 400/404 时 body.message 是可直接展示的中文原因
      throw new Error(body.message || `请求失败（${res.status}）`)
    }
    return body.data
  } finally {
    clearTimeout(timer)
  }
}

const DASH = '—'
const num = (v, unit = '') => (v === null || v === undefined ? DASH : `${v}${unit}`)

function pad(n) {
  return String(n).padStart(2, '0')
}
function clock(iso) {
  if (!iso) return null
  const d = new Date(iso)            // 后端返回 UTC，new Date 自动转本地时区
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export function toViewModel(data) {
  const m = data.metrics
  const cmp = data.compare
  const hasBaseline = data.baseline.nights > 0

  const cards = [
    {
      label: '在床时长',
      value: m.in_bed_text,
      foot: hasBaseline && cmp.in_bed_sec_delta !== null
        ? `较平时 ${cmp.in_bed_sec_delta >= 0 ? '+' : '-'}${Math.abs(Math.round(cmp.in_bed_sec_delta / 60))} 分`
        : DASH,
    },
    {
      label: '离床次数',
      value: num(m.out_of_bed_count, ' 次'),
      foot: hasBaseline && cmp.out_of_bed_count_delta !== null
        ? `较平时 ${cmp.out_of_bed_count_delta >= 0 ? '+' : ''}${cmp.out_of_bed_count_delta} 次`
        : DASH,
    },
    {
      label: '体动频次',
      value: m.motion_per_hour === null ? DASH : `${m.motion_per_hour} 次/小时`,
      foot: hasBaseline && cmp.motion_ratio !== null ? `是平时的 ${cmp.motion_ratio} 倍` : DASH,
    },
    {
      label: '室温均值',
      value: num(m.temperature.avg, ' ℃'),
      foot: m.temperature.min === null ? DASH : `${m.temperature.min}–${m.temperature.max} ℃`,
    },
  ]

  return {
    date: data.report_date,
    nightLabel: `第 ${data.night_index} 晚`,
    score: data.score,                       // null → 显示"数据不足，暂不评分"
    headline: data.headline,
    narrative: data.narrative,
    partial: data.partial,
    cards,
    issues: data.issues.map((item) => ({
      id: item.id,
      title: item.title,
      timeRange: item.window ? `${clock(item.window.start)}–${clock(item.window.end)}` : null,
      detail: item.detail,
      suggestion: item.suggestion,
      confidence: `${Math.round(item.confidence * 100)}%`,
      evidenceId: item.evidence,
    })),
    quality: data.data_quality.level,        // ok / low / insufficient
  }
}
```

刷新策略：

- 进入页面时**不要**带 `refresh`，命中缓存秒开。
- 用户点"重新分析"再传 `refresh=true`，按钮期间禁用，避免并发触发 429。
- 报告按天变化，不要放进首页 3 秒轮询。
- `partial=true`（当晚还没结束）的结果不会被缓存，所以前一次 `cached=true`、后一次变成 `cached=false` 属正常：说明当晚已结束，后端在按完整数据重算。前端可以按 `partial` 决定是否在标题旁标注"数据仍在累积"。

---

## 7 展示规范（答辩会被问）

1. **不要显示** `ai_error`、`model`、`generated_by`；这些是运维信息。
2. **不要**出现"血氧""心率""睡眠分期""深睡/浅睡""CO₂"等本项目没有的指标——后端也已把这些词列为禁用词。
3. 报告是**环境与卧床行为**的记录分析，不构成医疗诊断；页面底部保留一句免责声明。
4. `score` 是环境评分，不是睡眠质量医学评分，标题写"环境评分"更准确。
5. `null` 一律显示 `—`，不要显示 0、`-999` 或 `NaN`。
6. `metrics.temperature` 三项为 `null` 表示环境节点当晚无有效读数（占位值已被后端剔除），此时第四张卡显示"—"，不要写 0 ℃。

---

## 8 验收清单

- [ ] `score=null` 时显示"数据不足，暂不评分"
- [ ] `partial=true` 时不写"昨晚"，改为"数据仍在累积"
- [ ] `baseline.nights=0` 时四张卡不显示"较基线"
- [ ] 室温卡副文本是区间，不是基线差
- [ ] `issues[].window=null` 时不渲染时段标签
- [ ] 时间统一用 `new Date(iso)` 转本地时区显示
- [ ] 404 显示空状态，400 显示 `message` 原文
- [ ] "重新分析"按钮带 loading 且防重复点击
- [ ] 页面无 `ai_error` / `model` 等运维字段
- [ ] 底部有"不构成医疗诊断"声明

---

## 9 变更记录

| 版本 | 日期 | 变更 |
|---|---|---|
| V1.0 | 2026-12-01 | 首版：`/bed/report` 字段说明、界面映射、状态处理、参考实现与验收清单 |