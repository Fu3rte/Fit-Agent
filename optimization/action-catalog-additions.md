# 动作目录增补记录

## 街健动作补充

### 用户授权

用户在本会话说明：主练街头健身，使用产品时会逐步补充街健动作，当前最缺街健动作。审阅新增条目内容后答复「没问题，不用开摆荡接力版本」，授权写入目录并重签配套语料与评估数据集。

### 新增条目

| 编号 | 名称 | 英文名 | body_part | equipment | target | muscle_group |
|---|---|---|---|---|---|---|
| 9001 | 高位引体向上 | high pull-up | back | body weight | lats | lats |

- 动作定义：从静止悬垂起，以爆发力拉过下巴过杠，继续上拉让杠从上胸向下胸、下肋骨、上腹、腰际下移，终点为当日能控制的最高接触点；全程为纯拉，肩膀不上杠。
- 与既有条目的分界：`0652 引体向上` 止于下巴过杠；`0466 吉隆达胸骨引体向上` 大幅后仰、手肘在杠后；`0631 双力臂` 含过杠转换。目录此前没有「拉高但不转换」的条目。
- `muscle_group` 记为 `lats`（背阔肌），按用户要求让肌群字段落在背阔侧；同目录其余 22 条引体沿上游数据记为 `biceps`，本条为本规范确立后的写法。
- 别名：`高位引体`（zh）、`high pull up`（en），family 归 `pull-up`。
- 来源记为 `local:fit-agent/street-workout@2026-10-26`，无上游对应条目。

### 编号保留段

`9001` 起为本地新增动作的保留编号段，与上游数据 ID（当前最大 5201）分开，后续街健动作依次递增。

### 本次不含的内容

不含摆荡借力版本（kipping high pull-up）。严格版与借力版发力机制不同，需要时另开条目。

### 级联重签范围

目录由 1320 条增至 1321 条，以下内容按新内容重签：

- `action-supplements.candidates.json`、`action-supplements.published.json`：追加条目，catalog 哈希与数量同步，发布版本 `2026-10-26.3`。
- `action-field-mappings.json`、`action-retrieval-queries.json`：仅更新 catalog 哈希与数量，字段词表与标注不变。
- `action-supplement-reviews.json`：追加目录级决定，绑定新目录哈希。
- 评估数据集 `rebuild-v1`~`rebuild-v4`：corpus 增 1 行并按新来源重建，qrels 与查询标注不变，manifest 计数、文件哈希与发布摘要重签。
- 检索索引 `fit_agent_actions_current` 需重建一次。

新增条目未进入任何既有查询的相关性标注，qrels 等级未受影响。

## Phase 2：街健 core 增补、别名扩展与旧数据清理（2026-12-30.1）

### 用户授权与决策

1. 仅合并 `core` 级别新增街健动作 **62 条**（`9002..9063`，其中上肢/技能 28 条、下肢/核心/柔韧 34 条）。
2. **排除 `sw-up-064`（自由倒立走 / handstand walk）**，避免触发 `holdout` 无答案查询 `q-noanswer-008`。
3. 合并全部新增别名（含 `holdout-family` 别名），同步批准新 `core` 条目使用的 10 个 `family`：`arch-hold`、`bird-dog`、`copenhagen-plank`、`dragon-flag`、`hang`、`hollow-body`、`nordic-curl`、`shoulder-mobility`、`tibialis-raise`、`wall-sit`。
4. 字段规范：引体/双力臂/反向划船 `muscle_group` 统一按 `9001` 规范记为 `lats`（其中 `sw-up-044`、`sw-up-045` 已由 `biceps` 改为 `lats`）；扩展 `action-field-mappings.json` 的 `equipment` 与 `target` 枚举以保持与目录精确集合相等。
5. 清理 `0496`（反向腿弯举（凳上支撑））错配别名 `北欧腿弯举`，同时新增真北欧腿弯举（`9045` / `sw-lc-043`）。
6. 执行已审阅的旧数据删除（10 条）与安全修正（56 条），并修复历史漂移项。

### 字段映射扩展（`action-field-mappings.json`）

| 字段 | Canonical | 中文 | 同义词 | 使用条数 |
|---|---|---|---|---:|
| `equipment` | `rings` | 吊环 | 体操吊环、健身吊环 | 5 |
| `equipment` | `parallel bars` | 双杠 | 高位双杠、平行双杠、双杠架 | 3 |
| `equipment` | `pull-up bar` | 单杠 | 引体杆、引体向上杆、单杠架、横杠 | 14 |
| `target` | `tibialis anterior` | 胫骨前肌 | 胫前肌、小腿前侧 | 1 |

枚举数变化：`equipment` 28 → 31，`body_part` 10 → 10，`target` 19 → 20，`muscle_group` 29 → 29。既有 `0652`/`9001`/`0251`/`0677` 保持 `body weight` 不变，以免破坏居家/户外默认筛选与既有评估查询。

### 新增核心条目（`9002..9063`，共 62 条）

- 编号沿用本地保留段 `9002..9063`，追加写入 `actions.agent.json` 末尾；来源标记 `local:fit-agent/street-workout@2026-12-30`。
- 覆盖俄罗斯臂屈伸（`9002`）、负重/弹力带辅助双杠臂屈伸、各类引体与双力臂核心进阶、俯卧撑与划船核心变式、倒立支撑、龙旗、L-sit/V-sit、悬垂、空心体/弓身、哥本哈根侧平板、北欧腿弯举（`9045`）、胫骨前肌抬起（`tibialis anterior`）、靠墙静蹲与基础肩腕柔韧热身等。完整逐条明细见 `backend/dataset/actions.agent.json`（ID `9002..9063`）。

### 旧数据清理（删除 10 条 / 安全修正 56 条）

- **安全删除（10 条，均无 `fit-agent.db` 引用）**：
  - 重复条目：`1680`（留 `0422`）、`0296`（留 `1731`）、`1371`（留 `0088`）、`1394`（留 `0763`，`q-generation-005` `grade=2` 迁移至 `0763`）。
  - 损坏/乱码零别名条目：`0844`、`2203`、`2209`、`0543`、`3291`、`3641`。
- **安全修正（56 条）**：
  - 编码乱码 `в°` → `°`（4 条）：`0738`、`0739`、`0740`、`1464`。
  - 上游英文拼写错误（12 条）：`0316`、`0154`、`0382`、`0403`、`3546`、`0370`、`0859`、`0096`、`1418`、`1512`（同步修正中文名）、`2799`、`2800`（保留性别后缀避免与 `2799` 重名）。
  - 误译/步骤矛盾（7 条）：`3637`（`方向盘` → `健腹轮`，`body_part/target/muscle_group` 改为 `waist/abs/core`）、`1271`、`2462`（DB 引用保护，仅修正直杆/单杠命名与步骤）、`3313`、`1420`、`0014`、`0709`。
  - 错误/歧义别名移除（6 条）：`0496`（`北欧腿弯举`）、`0191`、`3669`、`1753`、`1754`、`0290`。
  - 无冲突性别后缀清理（27 条）：去除末尾 `（男）/（女）` 与 `(male)/(female)`，并去重与新标准名重复的别名。
- 其余 54 条需人工重写步骤或调整分类的缺陷暂缓处理，未改动。

### 级联重签与索引重建摘要

- 目录动作：**1321 → 1373**（+62 `core`，−10 删除）。
- 别名总数：**2111 → 5151**（现有条目新增 2811，新动作新增 281，移除旧别名 44，随删除清理 8，跳过冲突/已删项 14）；零别名条目：36 → 3（`2327`、`3669`、`3231`）。
- 预存漂移修复：`action-supplements.{candidates,published}.json` 的 `encoding_rule_version` 从 `retrieval-text-2026-10-14.1` 同步为 `retrieval-text-2026-10-14.2`；`action-retrieval-purpose-adaptation.json` 的 `queries_sha256` 同步至最新 `action-retrieval-queries.json`。
- `action-supplements.{candidates,published}.json`、`action-field-mappings.json`、`action-supplement-reviews.json` 升版至 **`2026-12-30.1`**，全部摘要按磁盘原始字节重签（`actions.agent.json` 与 `rebuild-v7/*` 严格 LF，根 `action-*.json` 保持 CRLF）。
- 评估集 `backend/dataset/evaluation/rebuild-v7`：`corpus.jsonl` 1321 → **1373**；`qrels.jsonl` 3679 → **3666**（删 13 条，迁 1 条 `1394→0763`，全量重算 `evidence.json_pointer`，更新 102 条 `evidence.excerpt`）；`queries.jsonl` 重算 146 条 `review.content_sha256`；`manifest.json` 计数、文件哈希与 `release.content_sha256` 重签。
- 代码与测试硬编码计数更新：`retrieval_support.py`、`test_evaluation_rebuild_v7.py`、`test_input_audit.py`、`check_business_profile.py`、`test_evaluation_dataset.py`（1321 → 1373，v7 qrels 3679 → 3666）。
- SQLite FTS5 索引 `backend/data/actions-fts.db` 通过 `ensure_fts_database()` 重建（当前实际检索后端已由旧文档所列 Milvus 切换为 SQLite FTS5）。

