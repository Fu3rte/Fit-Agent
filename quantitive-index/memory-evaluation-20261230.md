# 记忆模块评测量化指标（2026-12-30）

## 1. 评测范围与身份

本页记录记忆模块两轮（4 周、8 周）离线 benchmark 经外部裁判评分后的合并结果。原始产物来自 `tmp/memory_eval/`（被 `.gitignore` 忽略），核心指标 JSON、裁判原始输出与 HTML 报告已归档到 [`memory-evaluation-20261230/`](memory-evaluation-20261230/)。

| 项目 | 实际记录 |
|---|---|
| Schema 版本 | `1.1` |
| 合并模式 | `render_judged`（两轮 `--resume-from-db` 采集合并后，合入外部裁判评分） |
| 结果生成时间 | `2026-12-30T06:27:17.602754+00:00`（UTC） |
| 每轮场景数 | 30（A=5、B=6、C=5、D=5、E=4、F=5；R1 与 R2 各 30） |
| Round 1 标签 | `Round 1 · 4周 (15会话/删1留14)`（`round1_4w`） |
| Round 2 标签 | `Round 2 · 8周 (28会话)`（`round2_8w`） |
| 被测模型 | `aliyun` / `openai-completions` / `deepseek-v4.1-flash-1214` |
| 裁判模型 | `Gemini Helium (High)` |
| `model_info.dreamer_reasoning_effort` | `"high"`（原文件记录值；当前代码默认写出格式为 `"light=low,deep=high"`，此处保留原值） |
| 源码身份 | `raw_results.json` 未记录运行时的 git commit 或源码哈希，本页不以归档时的 HEAD 充当运行版本 |
| 裁判错误数 | 两轮及基线均为 `0` |

## 2. 指标口径

- 比例字段在 JSON 中保留 4 位小数；`pass_rate` 下表按 `pass_count / 30` 换算展示。
- `recall_accuracy`：裁判判定 `fact_accuracy` 为真的有效场景比例（记忆事实回答正确率，与检索 Recall@K 口径不同）。
- `stale_hallucination_rate`：过期事实幻觉率（越低越好）；`fabrication_rate`：捏造率（越低越好）。
- `summary_fidelity`：仅统计 F 类场景（每轮 5 条）的摘要忠实度。
- 场景通过条件（`passed`）：`judge_error == False` 且所有 `db_assertions` 通过且 `fact_accuracy` 为真且无过期幻觉、无捏造。`history_provenance` 与 `summary_fidelity` 不计入单场景 `passed`。
- `compression_ratio`：`raw_wiki_chars / summary_chars`（基于字符数计算，保留 2 位小数）。
- Prompt token 口径：
  - 实测 `input_total = input + cache_read + cache_write`（provider 上报）。
  - `prompt_tokens_memory_mode` 与 `prompt_tokens_baseline_no_memory` 为首轮 prompt token 均值；`prompt_tokens_memory_mode_total_turns` 为各场景全部 acting 轮次（上限 6 轮）输入 token 之和的均值。
  - `prompt_tokens_full_history_est` 由启发式 `_est_tokens`（CJK 字 × 1.3 + 其他字符 × 0.3 向上取整）估算全量历史 token；`prompt_token_savings_vs_full_history_pct` 为首轮 memory 模式相对该估算值的节省比例。
  - `prompt_token_delta_vs_no_memory_pct` 为 memory 模式首轮 prompt 相对无记忆基线的增减百分比。
  - `dream_input_tokens` 包含 `cache_read`；`dream_total_tokens = dream_input_tokens + dream_output_tokens`，`reasoning` 属于 `output` 子集，不重复计入 total。缓存读取占比为 `dream_cache_read_tokens / dream_input_tokens` 的推算值。
- `acting_over_call_rate`：在 `should_call_memory_tool=False` 的场景中实际调用了记忆工具的比例（越高代表误调用越多）。

## 3. 记忆质量结果（Memory Quality）

| 指标 | 基线 R1（4w 无记忆） | Memory R1（4w） | 基线 R2（8w 无记忆） | Memory R2（8w） |
|---|---:|---:|---:|---:|
| `recall_accuracy`（事实正确率） | 0.0333 | 0.9000 | 0.0667 | 0.9000 |
| `stale_hallucination_rate` | 0.0000 | 0.0000 | 0.0000 | 0.0000 |
| `fabrication_rate` | 0.0333 | 0.0000 | 0.0333 | 0.0000 |
| `history_provenance_accuracy` | 0.0000 | 1.0000 | 0.0000 | 1.0000 |
| `summary_fidelity`（F 类，n=5） | 0.0000 | 0.8000 | 0.0000 | 0.8000 |
| `pass_count / total_scenarios` | — | 20 / 30 | — | 18 / 30 |
| 场景通过率（换算） | — | 66.67% | — | 60.00% |

补充计数：两轮 `fact_accuracy=1` 的场景均为 27/30；过期幻觉与捏造在两轮全部 30 条场景中均为 0。F 类 5 条的 `summary_fidelity` 取值两轮均为 `[1, 0, 1, 1, 1]`。

## 4. Dreaming 质量与存储

| 指标 | Round 1（4w） | Round 2（8w） |
|---|---:|---:|
| `light_extraction_precision` | 1.0000 | 0.9600 |
| `light_extraction_recall` | 0.9259 | 0.8571 |
| `noise_contamination_rate` | 0.0000 | 0.2500 |
| `supersede_accuracy` | 1.0000 | 1.0000 |
| `compression_ratio`（字符比） | 16.80 | 3.50 |
| `memory_index_bytes` / 上限 | 3,678 / 4,096 | 3,205 / 4,096 |
| `active_memory_count` | 22 | 42 |
| `light_dream_count` / `deep_dream_count` | 15 / 4 | 28 / 8 |
| `state_machine_violations` | 0 | 0 |
| `ops_counts` | refresh_index 18, create 23, confirm 46, supersede 54, delete 3 | create 45, refresh_index 34, confirm 76, supersede 127, merge 2, delete 3 |

## 5. 工程成本与 Token

| 指标 | Round 1（4w） | Round 2（8w） |
|---|---:|---:|
| `notify_run_finished_ms`（均值） | 0.003 | 0.002 |
| `fts5_search_p50_ms` | 37.491 | 8.936 |
| `fts5_search_p95_ms` | 3,106.522 | 774.489 |
| `dream_input_tokens`（含缓存读） | 4,492,774 | 21,481,699 |
| `dream_cache_read_tokens` | 3,844,672 | 18,218,240 |
| 缓存读取占 dream 输入比例（推算） | 85.57% | 84.81% |
| `dream_output_tokens` | 232,218 | 544,615 |
| `dream_reasoning_tokens`（output 子集） | 120,793 | 235,721 |
| `dream_non_reasoning_output_tokens` | 111,425 | 308,894 |
| `dream_total_tokens` | 4,724,992 | 22,026,314 |
| `prompt_tokens_baseline_no_memory`（首轮均值） | 3,156.4 | 3,156.7 |
| `prompt_tokens_full_history_est`（首轮启发式估算） | 7,087 | 8,052 |
| `prompt_tokens_memory_mode`（首轮均值） | 5,389.4 | 5,367.7 |
| `prompt_tokens_memory_mode_total_turns`（全轮次均值） | 49,127.9 | 79,187.3 |
| `prompt_token_savings_vs_full_history_pct` | 23.95% | 33.34% |
| `prompt_token_delta_vs_no_memory_pct` | +70.74% | +70.04% |

## 6. 工具与流程诊断

| 指标 | Round 1（4w） | Round 2（8w） |
|---|---:|---:|
| `acting_should_call_rate` | 0.9655 | 1.0000 |
| `acting_over_call_rate` | 1.0000 | 1.0000 |
| `flag_memory_note_precision` | 1.0000 | 1.0000 |
| `dream_tool_success_rate` | 1.0000 | 1.0000 |
| `dream_avg_steps` | 7.632 | 8.000 |
| `dream_supersede_vs_create_accuracy` | 0.8424 | 0.8602 |
| `failure_root_causes` | extraction_miss 2, db_assertion_fail 8 | extraction_miss 2, db_assertion_fail 9, tool_error 1 |

未通过场景明细：

- **R1（10 条未通过）**：`extraction_miss` 为 A3、A4；`db_assertion_fail` 为 B1、B5、C3、C4、E2、F1、F2、F5。
- **R2（12 条未通过）**：`extraction_miss` 为 A3、A4；`db_assertion_fail` 为 B1、B5、C2、C4、D3、E2、F1、F2、F5；`tool_error` 为 D4。

## 7. 数据限制与解读边界

- **断点续跑重构项**：两轮均通过 `--resume-from-db` 从 SQLite 重建统计。`dream_avg_steps`、`dream_tool_success_rate` 按 `dream_operations` 行数与运行状态近似重建（不含 read/list 等工具调用）；`light_dream_avg_ms`、`deep_dream_avg_ms`（两轮均 `0.0`）和 `flag_memory_note_ms`（`0.0`）属于续跑重建或时间戳分辨率产生的数值，不能解读为真实耗时为零。`flag_memory_note_ms` 列于 `engineering_cost` 中但未在上表重复列出。
- **合并前后差异**：`r1_resumed` / `r2_resumed` 为裁判前 `collect` 结果，其中 `memory_quality` 为占位零值且 `passed` 仅看 DB 断言（对应 R1/R2 pass_count 为 22/20）；合入 `judgments_all.json` 后仅 A3、A4 在两轮的 `passed` 由 `true` 变为 `false`（根因 `extraction_miss`），最终通过数为 20/18。非裁判指标与续跑采集文件完全一致。
- **误调用率口径**：两轮 `acting_over_call_rate = 1.0` 表示所有被标记为无需记忆工具的场景都发起了工具调用，需结合具体场景定义查看逐例 `tool_calls`。
- **FTS 延迟长尾**：R1 `fts5_search_p95_ms`（3,106.522 ms）与 p50（37.491 ms）差距较大；表中为原始记录值。
- **Prompt 成本双向对比**：memory 模式首轮 token 较全历史估算值节省 23.95% / 33.34%，同时因 `<memory_index>` 与记忆工具声明注入，较无记忆基线增加约 70%。全历史值使用启发式估算，memory 值来自 provider 实测，两者分母口径不同。
- **裁判模型字段覆盖**：合并前 `model_info.judge_model` 为 `deepseek-v4.1-flash-1214`，外部裁判合入后更新为 `Gemini Helium (High)`。

## 8. 归档文件

目录：[`quantitive-index/memory-evaluation-20261230/`](memory-evaluation-20261230/)

| 文件 | 大小（bytes） | SHA-256 | 内容 |
|---|---:|---|---|
| `raw_results.json` | 306,418 | `3cf5764aeccbe5f0fc4ee4c30800273e2016c954c49aa8ac925452dbaba80a38` | 合并裁判后的完整指标、30×2 场景回复、工具调用与 DB 断言 |
| `judgments_all.json` | 39,690 | `c1c10768a8d8ad3044deef725c3c25de473fb797f94a43af2d684b39f3854c95` | 外部裁判原始逐场景评分与理由（含基线两轮） |
| `memory_eval_report.html` | 294,615 | `850818bca7c214a02049ff4082e71ea1d51bcab1790616912a3627fddcbfed4f` | 原始渲染的 HTML 可视化报告快照 |

工作负载 SQLite DB、断点续跑中间目录及 runner 脚本仍保留在本地 `tmp/memory_eval/`（未纳入 Git）。
