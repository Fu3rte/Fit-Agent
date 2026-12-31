# Fit-Agent

Fit-Agent 是本地运行的单用户力量训练助手，通过自然语言管理个人画像、训练计划与实际训练记录，并附带长期记忆、睡眠同步与运行观测能力。覆盖徒手及常见器械力量训练。

产品定位、业务功能、业务规则及验收场景见 [PRODUCT.md](PRODUCT.md)。

## 功能与使用

### 对话与业务确认

在对话页描述训练目标、经验、身高、体重，助手整理为画像快照并完整展示；点击快照的“确认保存”后由后端直接保存。画像包含训练目标、训练经验、身高（cm）、体重（kg）和性别。器械条件、可投入时间与伤病情况按本次任务生效。

描述或粘贴训练安排，或跟随消息上传 `.md`、`.txt`、`.html`、`.json` 文件（支持 UTF-8/BOM 与非 UTF-8 文本解码；原始与规范化后合计均 ≤100,000 B），助手整理为计划快照；点击“确认保存”保存为当前计划。只发送附件时，助手先完整读取内容，再询问处理要求。

描述已完成的训练，助手整理训练日期、动作、实际组数、次数、重量与感受；核对后点击“确认保存”写入训练记录。

计划生成与调整由对话发起。调整参考最近 10 条训练记录，展示修改位置、原值、新值、理由与依据；确认后保存完整新版本。历史计划版本与已有训练记录保持完整。待确认的画像、计划或训练记录提案可通过对话取消。

保存只接受对应快照的“确认保存”按钮。聊天文字、附件内容、工具结果与模型参数都不产生保存授权；多份内容待确认时逐份确认。

会话侧栏支持查看历史、编辑消息、重新生成回答、运行中补充文字或附件（Steering）与撤回、停止运行、删除会话。对话区提供思考折叠、流式 GFM 表格、上下文窗口徽标（Token 使用与分解）、Overview 轮次时间轴与 Span 详情。

### 独立页面

- 画像页：展示已保存画像五字段与长期记忆预览卡片（活跃条目数、最近造梦时间、7 类记忆条目）。
- 计划页：展示当前计划与已保存版本，历史版本以侧栏详情查看。
- 训练记录页：按日期筛选、分页查看已保存记录与逐组详情。
- 侧栏：模型服务配置、手环同步与 14 天睡眠图表、明暗主题。

### 动作检索

助手在查询动作、生成或调整计划时调用动作检索：输入名称、别名、英文名或描述，结合器械、训练部位与目标肌群筛选，先返回最多 5 条候选及匹配说明，再按动作 ID 读取完整步骤与重量口径。

召回使用本地 SQLite FTS5 双分词索引（unicode61 + trigram、CJK 预分词、BM25 加权、否定器械解析，数据库 `backend/data/actions-fts.db`），首次检索时自动校验并按需构建；随后由 DashScope Rerank 重排。条件评估结合任务用途、训练环境、本次声明的可用/不可用/排除器械与排除动作 ID；动作查询绕过环境默认，计划生成与动作替换在居家或户外环境下默认仅徒手动作可用。检索服务未配置或不可用时，动作查询直接报错，画像、计划、记录与历史浏览继续可用。

### 长期记忆与梦境

记忆以 Wiki 条目形式持久化，支持 7 类记忆（preference、fact、constraint、injury、goal、habit、summary）、引用证据、条目关联与谱系替代，并提供会话正文与 Wiki 的 CJK FTS5 检索。数据库结构见 `backend/app/infrastructure/persistence/sqlite/migrations/017_memory_wiki.sql`。

主 Agent 通过 5 个只读/标记工具（`search_sessions`、`read_session_entries`、`search_memory`、`read_memory`、`flag_memory_note`）访问记忆，运行时注入 ≤4096 字节的 `<memory_index>` 背景内容。Wiki 写入由后台 Dreamer 完成：调度器按轮次阈值、空闲时长与变更数触发 light/deep 梦境，使用 13 个梦境工具增删改条目并维护审计记录；支持手动触发 `POST /api/memory/dream`。HTTP 侧提供预览、梦境列表、手动造梦、详情与删除 5 个端点。

### 睡眠同步

侧栏“手环同步”支持小米账号二维码配对、凭据 Fernet 加密存储、手动同步与断开连接；画像页展示 14 天睡眠 KPI 与分阶段堆叠柱状图。睡眠同步默认关闭，启用后可在对话中通过 `get_sleep_summary` 查询近 14 天汇总，配合 `mi-health-recovery` 技能做恢复评估。

### 技能与运行约束

内置 `training-theory`（训练原理、计划编排、动作技术、渐进与记录、停滞与调整，含 15 篇 references）和 `mi-health-recovery` 两个技能，共向 Agent 提供 31 个工具（25 个业务/记忆工具与 6 个文件沙箱工具）。系统提示由 12 个固定顺序章节组成（含动态技能目录），首条用户消息时懒加载构建。

每次正式运行最多发起 64 次模型请求，总预算 300 秒；会话级限流 10/minute。达到上下文阈值时执行压缩，模型溢出时恢复；运行失败、取消或超时都会写入明确的停止原因。模型协议支持 `openai-completions` 与 `anthropic-messages`。

## 快速开始

前置环境：Python 3.13+、uv、Node.js、npm。动作重排需要 DashScope 密钥；睡眠同步需要小米手环与小米账号。

在仓库根目录安装依赖：

```bash
npm install
npm --prefix frontend install
uv sync --project backend
```

启动前后端开发服务：

```bash
npm run dev
```

打开 `http://localhost:5173`。后端监听 `127.0.0.1:8000`，Vite 将 `/api` 请求代理到后端。首次使用先在侧栏配置模型服务。

## 配置

### 模型服务

- 在侧栏设置中填写协议、Base URL、模型 ID 与 API Key，可填服务标识 `provider`（如 `stepfun`、`openrouter`）。协议为 `openai-completions` 或 `anthropic-messages`。
- `provider` 省略、为空或仅空白时使用协议值；有内容时去除首尾空白。保存、测试、正式运行与配置读取使用同一规则。
- Base URL 支持 HTTP 与 HTTPS，可指向本机、局域网或公网。HTTP 会明文传输 API Key 与对话数据。
- 打开弹窗时 API Key 默认隐藏，可通过右侧按钮切换显示。保存与测试都要求非空 Key；修改 Base URL 时需一并提交对应 Key。
- 保存与测试独立。测试检查流式响应与工具调用并展示结果和耗时，不保存配置、不修改业务数据；测试可能产生费用。
- 未配置有效模型时阻止新的模型运行；配置入口、历史浏览与快照确认仍可使用。确认保存不调用模型。
- 清除凭据移除全部配置字段，业务数据与会话保持完整。配置重启后保留，修改只影响后续运行。

### 检索与运行配置

写入 `backend/.env`；`backend/.env.example` 给出 `RERANKER_*` 四项示例，其余变量按需设置：

| 变量 | 作用 |
| --- | --- |
| `RERANKER_MODEL` | DashScope 重排模型 |
| `RERANKER_BASE_URL` | 重排完整请求地址（HTTPS，带接口路径） |
| `RERANKER_API_KEY` | 重排服务密钥 |
| `RERANKER_TIMEOUT` | 重排超时秒数，默认 `10` |
| `FIT_AGENT_FRONTEND_PORT` | 前端端口，默认 `5173`，同时用于后端 Host/Origin 边界 |
| `FIT_AGENT_SQLITE_TIMEOUT_SECONDS` | SQLite 连接超时秒数，默认 `5.0` |
| `FIT_AGENT_RUN_BUDGET_SECONDS` | 单次运行预算秒数，默认 `300` |
| `FIT_AGENT_COMPACTION_RESERVE_TOKENS` | 压缩预留 Token 数 |
| `FIT_AGENT_COMPACTION_KEEP_RECENT_TOKENS` | 压缩保留最近 Token 数 |
| `TIKTOKEN_CACHE_DIR` | 离线环境预置 tiktoken 编码目录，默认编码 `o200k_base` |

### 评测配置

- 本地 Ragas 裁判读取聊天中已保存的完整模型配置，支持 `openai-completions` 协议。
- Langfuse：`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`，可选 `LANGFUSE_BASE_URL`（Cloud 默认 `https://cloud.langfuse.com`）；当前评测平台配置。
- LangSmith：`LANGSMITH_API_KEY`、`LANGSMITH_ENDPOINT`；历史平台配置，langsmith 包经传递依赖保留，历史链路可读。

### 前端端口

前端端口由启动环境变量 `FIT_AGENT_FRONTEND_PORT` 统一配置，默认 `5173`，合法范围 `1–65535`。`npm run dev` 走 `scripts/dev.mjs`：从配置端口起逐个探测空闲端口（同时检查 `127.0.0.1` 与 `::1`，Vite 监听 `localhost` 时可能只占用 IPv6），把选中的端口打印到终端并注入前后端两个进程，两边始终共享同一配置，后端仅允许本地 8000 和该端口的 Host/Origin。Vite 启用 `strictPort`。端口配置在进程启动时读取，修改后重启前后端。

PowerShell 中使用自定义端口：

```powershell
$env:FIT_AGENT_FRONTEND_PORT = "5176"
npm run dev
```

打开 `http://localhost:5176`。`npm run dev:frontend` 直接遵守配置端口，端口被占用时明确报错；需要顺延效果时使用 `npm run dev`。

独立启动时，在两个终端分别执行：

```bash
npm run dev:backend
npm run dev:frontend
```

后端命令等价于在 `backend` 目录执行：

```bash
uv run --env-file .env python -m uvicorn app.interfaces.http:app --reload --host 127.0.0.1 --port 8000
```

## 技术栈

- **Agent：单 Agent Loop**。基于 ReAct 范式的执行循环、工具调用、上下文压缩与固定技能库。
- **后端：FastAPI**。46 个 HTTP 端点，覆盖对话执行、会话历史、编辑与重新生成、Steering、取消、结构化确认、业务查询、记忆与可观测性。Agent 使用业务、记忆与文件工具；独立确认 HTTP 接口负责结构化授权、直接保存与原操作状态查询。
- **数据校验：Pydantic**。定义并校验接口输入、工具参数及业务数据结构，请求路径 UUID 与响应身份头严格校验。
- **动作检索：SQLite FTS5 + DashScope Rerank**。本地双分词索引召回，条件评估与重排，首次检索时校验并按需构建索引。
- **持久化：SQLite**。通过 aiosqlite 保存画像、会话消息、运行与操作记录、快照、计划、训练记录及记忆 Wiki，迁移版本 17，STRICT 表与外键校验开启；主库 `backend/data/fit-agent.db`，观测 Span 独立写入 `backend/data/trace.db`，动作 FTS5 独立写入 `backend/data/actions-fts.db`。启动恢复中断操作，业务保存使用事务。
- **前端**。React 19、TypeScript、Vite 7、Tailwind CSS 4、Shadcn/Radix、Recharts、react-markdown + remark-gfm；类型由后端 OpenAPI 与 SSE Schema 生成。
- **评测（开发依赖）**。MTEB 计算检索指标，Langfuse 管理实验与上传，Ragas 完成本地生成评分，外部裁判处理生成评分。

## 项目结构

```text
backend/app/                 FastAPI 接口、应用、领域、Agent、AI 及基础设施分层
backend/app/interfaces/      HTTP 入口与 http_api/ 下 8 个路由模块（routes/ 7 个 + client_attempts.py）
backend/app/application/     session、business、memory、health 应用服务
backend/app/domain/          session、business、memory 领域模型
backend/app/agent/           ReAct 循环、工具、提示、预算治理、观测与报告
backend/app/ai/              模型协议适配器与能力目录
backend/app/infrastructure/  SQLite 仓储与 001–017 迁移
backend/dataset/             只读动作目录与版本化评测数据
backend/skills/              Agent 技能（training-theory、mi-health-recovery）
backend/evaluation/          检索、场景、技能评测与结果汇总
backend/test/                pytest 测试与 check_* 自检脚本
frontend/src/                React 应用（app、components、features、lib）
frontend/scripts/            类型生成与 19 个契约/UI/HTTP 检查脚本（共 21 个 .mjs）
rules/                       ast-grep 静态规则（4 条）
.githooks/                   pre-commit 超时门禁
scripts/                     统一启动与超时检查脚本
backend/scripts/             OpenAPI 与 SSE Schema 导出
tmp/                         本地临时产物（gitignore）
```

## 质量门禁与验证

仓库级门禁在根目录执行：

```bash
npm run check:all
```

`check:all` 依次执行 `check:timeouts`（子进程与 HTTP 超时规范）、`check:ast-grep`（`sgconfig.yml` + `rules/` 4 条规则）、`check:backend`（ruff 与 13 个核心契约 pytest 文件）。`check:timeouts:all` 扩展为全仓扫描；`.githooks/pre-commit` 在提交前检查暂存文件的超时规范。子进程与 HTTP 调用超时上限为 300 秒，常驻进程可加 `timeout-exempt: daemon` 豁免标记。`check:backend` 使用 Windows 路径 `backend\.venv\Scripts\python.exe`，其他平台需按实际 venv 路径调整。

后端测试与报告：

```bash
uv run python -m pytest
uv run ruff check .
uv run python -m app.agent.trace_report metrics
uv run python -m app.agent.trace_report show --run-id <UUID>
```

`backend/test` 包含 69 个 pytest 文件（1439 个用例）与 12 个 `test/check_*.py` 端到端自检脚本，形如 `uv run python -m test.check_business_profile`；部分脚本依赖真实模型服务。评测入口位于 `backend/evaluation`，在 `backend` 目录执行，示例：

```bash
uv run --locked --env-file .env python -m evaluation.retrieval run --dataset dataset/evaluation/rebuild-v7 --groups hybrid --rerank
uv run --locked --env-file .env python -m evaluation.langfuse_scenarios run --purpose validation --scoring-mode external
uv run --locked python -m evaluation.summary report --source temp/scenario-langfuse/runs/<run_id>
```

运行观测默认只写本地 `backend/data/trace.db`。需要导出到 Langfuse Cloud 时，在服务端环境显式开启后重启：

```bash
FIT_TRACE_CLOUD_ENABLED=true
LANGFUSE_PUBLIC_KEY=<项目公钥>
LANGFUSE_SECRET_KEY=<项目密钥>
LANGFUSE_BASE_URL=<Langfuse 地址>
FIT_TRACE_ENVIRONMENT=production   # 或 development
FIT_TRACE_RELEASE=<可选版本标记>
```

开启后后台线程批量上报白名单观测字段与客户端尝试遥测；关闭时不创建 Cloud 客户端、不校验上述凭据、不发起网络请求。

前端在根目录或 `frontend` 目录执行：

```bash
npm --prefix frontend run build
npm --prefix frontend run check:api-types
```

`build` 完成 TypeScript 检查与 Vite 构建，`check:api-types` 校验生成类型与后端 OpenAPI/SSE Schema 的一致性，`npm --prefix frontend run gen:api` 重新生成类型。前端主题验证脚本包括 `verify:profile`、`verify:workout`、`verify:plan`、`verify:runs`、`verify:attempts`、`verify:stability`、`verify:confirm`、`verify:confirm:http`、`verify:provider`、`verify:provider:http`、`verify:markdown`。

## 文档

- [README.md](README.md)：运行方式、配置、功能使用、技术栈与验证入口。
- [PRODUCT.md](PRODUCT.md)：产品定位、业务功能、业务规则及验收场景。
