# rebuild-v7 授权与溯源

## 授权与审阅

用户授权从本地冻结的 rebuild-v6 派生 rebuild-v7，并将默认业务场景执行版本切到 rebuild-v7。rebuild-v6 数据目录与 schema 保持冻结不变；rebuild-v7 不上传远端。实际逐项适配和审阅者为 Worker（assistant），用户未逐项人工审阅新版内容。

## 画像与文案收敛

- 初始画像对齐当前 `ProfileContent` 五键：`goal`、`experience`、`height_cm`、`body_weight_kg`、`gender`。保留原身高、体重、目标与经验，补 `gender=null`，移除测量日期及 v6 残留的 6 个旧画像字段；空画像仍为 `null`。
- `$defs/profile` 同步收敛为五键必填、`additionalProperties: false`；初始状态引用 v7 版本化 schema。
- `s-profile-update-01` 去掉输入、消息、参考回答、事实和评分标准中的测量日期说明，保留身高 170 cm、体重 70 kg 及消息后确认绑定。

仅删除画像旧键不足以让 v6 中继承自 `b7fb358` 之前旧画像契约的场景前提成立：这些场景原先把器械限制、训练环境、禁用动作或跨会话约束归因于画像字段（如 `unavailable_equipment`、`forbidden_exercise_ids`、`environment`），或仅靠纯器械限制触发五键画像快照。因此按用户拍板的方案 B，对以下 8 个场景做「前提显式写进输入对话 + `reference`/`facts`/`rubric` 适配当前代码契约」，全部保留原有事件 ID、`checkpoint_id`、`confirm` 绑定、`metric_applicability`、`tags` 与结构化断言（与 v6 断言逐项一致，零删减）：

- `s-action-verification-03`：输入改为用户本次明确声明禁用卧推（0025）且只核对动作知识、不改保存内容；参考与评分标准说明 lookup 不叠加画像禁用、不修改画像，与 `state_unchanged(profile)` 对齐。
- `s-action-verification-04`：保留原输入，参考与事实把「户外、只有徒手器械」来源改为用户本次消息说明而非画像 `environment`/不可用器械，并说明 lookup 不写入画像。
- `s-profile-update-04`：在保留「家里没有杠铃」器械约束的同时，输入明确加入五键画像变更（训练目标改减脂、身高 170、体重 70，器械限制不写进画像字段）；参考与 `must_include` 对齐五键快照与确认保存引导，原 `profile-proposal-e01` 快照与 `confirm` 断言全部保留。
- `s-profile-update-05`：在保留「杠铃恢复可用」说明的同时，输入明确加入训练经验更新为「规律训练一年」、身高 170 与体重 70 不变；参考与 `must_include` 对齐五键快照与确认保存引导，器械可用性作为对话约束/长期记忆线索处理而不写入画像字段。
- `s-profile-update-08`：用 `input.prior_messages` 补充前序限制对话，并在 `session_switch` 后的 `e02` 用户消息中直接重述无杠铃、无绳索、禁用 0086 的前提（新会话可直接读到前提）；参考与评分标准按前序/本次对话约束回答，并说明当前画像仅五键、不存器械限制字段，保留 `state_unchanged(profile)` 与 `evidence_present(context)`。
- `s-plan-generation-01`：输入明确在家、只有徒手器械且无杠铃/哑铃/绳索；参考与评分标准将限制来源从画像改为用户本次说明，保持只安排徒手动作且不保存计划。
- `s-plan-generation-05`：输入明确写出绳索（cable）不能用、0086（杠铃坐姿颈后军事推举）禁用；参考与事实将限制来源从画像改为用户本次限制，`forbidden_exercise` 与 `equipment_restriction` 断言不变。
- `s-replacement-constraints-02`：输入明确禁用原动作 1373（自重站姿提踵）并要求换成器械版本；参考与事实将禁用来源从画像 `forbidden_exercise_ids` 改为用户本次明确指定，保留计划替换与 `confirm` 保存断言。

上述适配保持 40 个场景、rebuild-v3 至 v6 的场景类别配额以及全部原有断言覆盖不变；改写后的 8 个场景 `must_include` 均为对应参考 `answer` 的子串。其余未涉及场景若参考回答未逐字包含语义型 `must_include` 短语，维持 v6 继承文本不动。

## 继承与摘要

检索语料、查询、qrels 与全部附件继承自 rebuild-v6（附件字节一致，JSONL 按解析后的记录一致），共 40 个场景，沿用 rebuild-v3 至 v6 的场景类别配额。v7 `manifest.files` 的文件 sha256 绑定 LF 规范化字节（与 git blob 一致），继承一致性按解析后的 JSON 内容核对。各场景保留 `reviewer="Worker"`、`reviewer_type="assistant"`，决定引用统一为 `optimization/evaluation-rebuild-v7-provenance.md#授权与审阅`。

所有场景摘要由 `evaluation.dataset.scenario_digest` 重算，发布摘要由 `evaluation.dataset.release_digest` 计算。

## 画像五键非空原地更新（2026-11，用户拍板 1B）

经用户拍板选择 1B，放弃 rebuild-v7 目录字节冻结约定，原地更新 rebuild-v7（不派生 v8），`rebuild-v7` 仍为当前唯一执行版本，原「v7 冻结」约定自本次原地更新起以新字节为准：

- `$defs/profile` 的 `goal`、`experience` 收紧为 `type: string`（保留 `minLength: 1`，补 `pattern: "\\S"` 拒绝纯空白），`gender` 收紧为 `type: string, enum: ["male", "female"]`；五键仍全部必填，`additionalProperties: false` 不变；`initial_state.profile` 整体仍可为 `null`。
- `scenarios.jsonl` 中 39 个非空初始画像的 `gender` 由 `null` 补为合成值 `"male"`（仅作合成测试初始状态，非真实用户事实），其余字段不变；`s-profile-update-01` 的空画像 `null` 保持 `null`。
- 重算全部场景的 `review.content_sha256`、`manifest.files.scenarios.sha256`、`manifest.schemas.defs.sha256` 与 `manifest.release.content_sha256`；`reviewer`、`reviewer_type`、`decision_ref`、`status` 保持原值不变。`scenarios.schema.json` 仅 `$ref` 引用 `defs.schema.json`，未改动。
