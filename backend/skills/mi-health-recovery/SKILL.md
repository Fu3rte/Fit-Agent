---
name: mi-health-recovery
description: 近 14 天小米手环睡眠数据查询与恢复评估指引，用于辅助训练计划调整、数据新鲜度核对、不可用状态回退与安全底线。
---

# mi-health-recovery：小米手环近 14 天睡眠恢复指引

本技能用于规范如何读取、解释并谨慎应用小米手环近 14 天的只读睡眠数据，辅助训练计划调整。业务规则与工具契约始终优先于本技能。

## 1. 工具选择与参数

- **唯一只读工具**：`get_sleep_summary`。参数契约（`SleepSummaryArguments`，禁止额外字段）：
  - `days`：回溯天数整数，范围 1–30，默认 14。
  - `start_date` / `end_date`：可选日期范围，格式 `YYYY-MM-DD`；显式指定范围时按范围读取。
  - `refresh`：布尔值，默认 `false` 仅读本地缓存、不触发云端同步；仅在用户明确要求同步最新数据时传 `refresh=true`。
- 相对日期先通过 `calculate_date` 以 `business_context.business_date` 为基准换算为 `YYYY-MM-DD` 再传入日期参数，禁止心算或使用系统日期。
- 仅用于恢复评估与训练计划调整参考，不自动写入或覆盖 `profile`、`plans` 或 `workouts`。

## 2. 返回结构与字段口径

业务负载对应 `SleepSummaryResponse`：
- `status`：取值 `ok`、`disabled`、`unpaired`、`auth_expired`、`unavailable`；非 `ok` 时按第 5 节回退处理。
- 其余顶层字段：`meta`（`SleepMeta`）、`summary`（`SleepPeriodStats`）、`nights`（`SleepDailySummary` 列表）与 `warnings`（字符串列表，含缓存过期或输出预算裁剪提示）。

### 2.1 同步状态与数据新鲜度（`meta` / `SleepMeta`）

- `last_synced_at`：上次云端同步完成的 UTC ISO 时间；`last_synced_local`：对应的本地时区时间（`YYYY-MM-DD HH:MM`）。
- `data_as_of`：缓存最新一晚数据的截止时间（最新一晚醒来时间，缺失时为日期），无数据为 `null`；`source`：数据来源标识。
- `stale`：本地缓存是否过期（距上次同步超过 15 分钟或同步未成功刷新）。每次引用睡眠数据时，如实反映 `meta.last_synced_local`、`meta.last_synced_at` 与 `meta.stale`；若 `meta.stale` 为 `true` 或数据存在延迟，必须明确标注实际同步时间并提示可传 `refresh=true` 同步，禁止当作当前实时状态。

### 2.2 周期汇总（`summary` / `SleepPeriodStats`）

- 覆盖与分期：`days_requested`（请求天数）、`nights_with_data`（有数据夜数）、`nights_with_stages`（有深/浅/REM 分期数据的夜数）。
- 时长均值（分钟，无数据为 `null`）：`avg_asleep_minutes`（按 `nights_with_data` 平均，含当日小睡合并时长）、`avg_awake_minutes`；`avg_deep_minutes`、`avg_light_minutes`、`avg_rem_minutes` 仅在 `nights_with_stages` 中有分期的夜晚间求均值（四舍五入取整）。
- 效率与评分：`avg_sleep_efficiency`（非空夜间效率均值，单晚效率为夜间睡眠 / (夜间睡眠 + 夜间清醒) 的百分比，保留 1 位小数）、`avg_sleep_score`（非空睡眠评分均值，保留 1 位小数）。
- 短睡眠与趋势：`short_sleep_nights` 与 `short_sleep_dates`（当日 `total_asleep_minutes` 严格小于 360 分钟即 6 小时的夜数与日期列表）、`nights_7h_plus`（睡眠达 7 小时的夜数）、`last_3_nights_avg_asleep_minutes`（近 3 晚平均睡眠分钟数）。
- 极值：`min_asleep`、`max_asleep`、`min_awake`、`max_awake`，结构为 `{date, minutes}`（`SleepExtremum`），无数据为 `null`。
- 作息范围：`earliest_bedtime_local`、`latest_bedtime_local`（按跨午夜规则排序，23:40 早于 01:30）、`earliest_wake_time_local`、`latest_wake_time_local`，格式均为 `HH:MM`。
- 指标可用性：`available_metrics` 与 `unavailable_metrics` 互补划分 8 项：`asleep_minutes`、`awake_minutes`、`sleep_efficiency`、`bedtime_wake_time`、`sleep_stages`、`sleep_score`、`hrv`、`sleep_heart_rate`。解读分期或评分前先核对 `nights_with_stages`、`available_metrics` 与 `unavailable_metrics`；不可用指标如实说明缺失，不用 0 或估算值补齐。
- `latest_night`：有数据的最后一个自然日汇总（`SleepDailySummary` 或 `null`）；`nights` 按 `date` 升序排列。

### 2.3 每日明细与分段（`nights` / `SleepDailySummary`）

- 标识与日期：`date`（本地日期 `YYYY-MM-DD`）、`timezone`（时区）、`sessions_count`（片段数）。
- 时长与分期：`total_asleep_minutes`（含当日小睡的合计入睡分钟数）、`deep_minutes`、`light_minutes`、`rem_minutes`、`unstaged_minutes`（未分期时长）、`awake_minutes`、`nap_minutes`（小睡分钟数）、`has_stages`（是否含分期数据）。
- 效率与评分：`sleep_efficiency`、`sleep_score`（均可为 `null`）。
- 起止时间：`bedtime`、`wake_time` 为 UTC 时间字符串；`bedtime_local`、`wake_time_local` 及 `earliest/latest_bedtime_local`、`earliest/latest_wake_time_local` 等带 `_local` 后缀字段已换算为本地时间，无需手动加 8 小时。多段睡眠锚定最长片段（非小睡优先，按入睡时长、片段时长、开始时间依次择优）的起止时间。
- 分段明细 `sessions`：每项含 `start_local`、`end_local`、`asleep_minutes`、`awake_minutes`、`has_stages`、`is_nap`。
- 输出预算（6000 字符）超限时，工具先省略各晚 `sessions` 明细，再按时间从早到晚裁剪 `nights` 并在 `warnings` 注明保留范围，极端情况仅保留 `status` 与 `warnings`；此时 `summary` 仍覆盖完整查询窗口，禁止拿裁剪后的 `nights` 子集自行重算周期均值。

## 3. 14 天睡眠评估与训练调整原则

结合工具返回的真实数据，重点核查平均睡眠时长与覆盖夜数、短睡眠夜数及日期分布、深睡与 REM 时长均值、近 3 晚平均与 14 天均值的趋势对比、以及入睡与醒来时间的作息稳定性：

- 睡眠数据仅作**只读辅助参考**，不单独触发自动改计划；需结合用户主观体感与实际训练记录综合判断，并明确区分「客观睡眠数据」与「助手建议」。
- 连续多晚睡眠不足或 14 天均值偏低时，优先建议调整训练容量与高神经负荷动作（如适度降低组数或强度）；需要专业调整分析时，同时读取 `skills/training-theory/SKILL.md` 中相关主题。
- 单晚波动不作为大幅调整计划的唯一理由。
- 正式调整计划时，仍须遵守业务规则：取得已保存画像与近期实际训练记录后，将引用的睡眠客观依据（日期范围、均值、短睡眠夜数等）写入 `prepare_plan_adjustment` 的 `notes`，创建待确认快照并等待用户点击确认按钮保存。聊天文字不构成保存授权。

## 4. 数据诚实边界

- 小米手环睡眠接口不包含 **HRV、睡眠心率、血氧或呼吸率**（`hrv` 与 `sleep_heart_rate` 恒列入 `unavailable_metrics`）；严禁编造、估算或假设这些指标。
- 缺失日期或字段必须如实说明，不猜测、不补全；区分「无分期数据」与「分期时长为 0」。

## 5. 不可用回退

- 若工具返回 `disabled`、`unpaired`、`auth_expired` 或 `unavailable`：
  - 简洁说明当前不可用原因（未启用、未绑定、授权过期或暂不可达），需要时提示用户在健康设置中检查启用、绑定或授权状态。
  - **不编造指标**，直接继续基于用户主观反馈与已有训练记录的纯训练记录调整，**不阻断**画像、计划与训练记录主流程。

## 6. 医疗安全基线

- 消费级睡眠监测不等同于医疗诊断，其数值仅供参考，应以身体实际感受和医生判断为准。
- 出现持续严重失眠并伴随日间晕厥、胸痛、心悸等急性症状时，**立即停止高强度训练建议**并提示就医评估。
- 出现剧烈胸痛、晕厥、严重呼吸困难等紧急危险症状时，提示用户**立即寻求急救**。
