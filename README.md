# EthnoMedOne

[![CI](https://github.com/Liubailu-code/EthnoMedone/actions/workflows/check.yml/badge.svg)](https://github.com/Liubailu-code/EthnoMedone/actions/workflows/check.yml)

**面向民族药与网络药理学研究的证据溯源与科研工作流平台。**  
*An evidence-grounded research assistant and recoverable workflow platform for ethnomedicine and network pharmacology.*

在传统民族药与网络药理学调研中，研究者常常需要跨库手工查表，容易遇到同名异物错配、万级关联路径难以筛选、文本文献与结构证据割裂，以及大模型问答无法溯源等问题。EthnoMedOne 将**版本化 Neo4j 图谱**、**图约束混合检索**、**受控多步 Agent** 与**带人工审批门禁的可恢复报告工作流**整合到同一套 FastAPI 应用中，让每条结论都能回读到具体的发布版本与来源记录。

整个系统**默认离线可用**：不需要 LLM 密钥或私有数据集，直接用内置合成演示即可完整体验；需要自然语言规划、多跳工具调用或后台长任务编排时，再按需接入 Neo4j、PostgreSQL、OpenAI 兼容模型与只读 MCP。

> **研究边界声明**：本项目仅用于科研数据探索与证据溯源，不提供医疗诊断、处方或个人用药建议。图谱关联与文本共现均不代表药效、因果机制或临床疗效；身份匹配等级（A/B/C）仅表示实体对齐元数据，不代表证据强度。

---

## 核心能力

### 1. 版本化知识图谱与证据溯源
- **固定读取上下文（`ReadContext`）**：单次查询、分页续读与跨页跳转均绑定一致的 `core / evidence / identity / profile` 发布版本，避免发布切换导致前后结果漂移。
- **确定性图工具**：支持药材/成分/靶点实体解析与同名歧义澄清、实体档案详情、两药及多药共同成分、靶点与活性汇总、反向查询以及受预算限制的局部子图。
- **严格参数化访问**：所有图查询封装在固定白名单工具中，禁止模型生成或执行任意 Cypher / SQL。

### 2. 图约束混合检索与外发治理
- **受控文本发布**：文本经切片、敏感临床段落隔离（`clinical_restricted`）与人工审核清单校验后发布至独立 `TextState`，向量节点（`ChunkEmbedding`）与文本投影解耦。
- **自适应混合召回**：支持 CJK 全文词法 + 向量检索 + RRF 融合；小范围候选（`≤ 200`）采用精确余弦，大范围采用有界 ANN 过采样并显式返回 `coverage_warnings`，终排后可回填 1 跳来源台账。
- **显式外发开关**：本地文本检索、问答模型共享、问题向量编码、外部重排与报告模型摘编分别由独立开关授权，默认全部关闭，异常时不静默回退。

### 3. 受控科研问答与可恢复报告工作流
- **探索问答（`/api/research`）**：默认走离线确定性引擎；开启 LangGraph 联网模式后，支持多跳固定工具调用、步数/轮次/时间预算控制、工具参数纠错、有限次输出自修复回环，以及可选的逐字引文核验与独立 Evidence Judge。仅在 `auto` 模式且模型不可用时显式降级（`degraded: true`）。
- **双审批报告工作流（`/api/workflows/reports`）**：覆盖实体消歧、图谱与已审核文本采集、内容哈希绑定的**范围审批**与**终审**双门禁、幂等 `operation_key`、实时 SSE 阶段推送（支持 `Last-Event-ID` 断点续传）、任务取消与草稿重试。
- **后台持久化 Worker**：显式启用 PostgreSQL 与 `ETHNOMED_REPORT_ENGINE=langgraph` 后，独立 Worker 通过 LangGraph `PostgresSaver` 与审计账本协同推进任务，支持并发执行、瞬态错误指数退避与进程崩溃无重复提交恢复。

### 4. 增量入库审核、只读 MCP 与可观测
- **可控增量管线**：提供 JSON/Markdown 语义与标题切片、PubMed 限速断点采集、Docling PDF 文字层/表格暂存，以及基于 PostgreSQL 的命名空间隔离关系审核（`accept / reject / withdraw`）与两版增量发布撤回传播。
- **只读 MCP `stdio` 接口**：复用到同一套固定工具注册表，支持发布版本资源读取与固定上下文溯源。
- **脱敏可观测**：`/api/research` 持久化脱敏执行概要；可选开启 OTLP/HTTP 导出对接自托管 Langfuse，仅上报阶段、耗时、引用数与用量元数据，不泄露原始语料与密钥。

---

## 系统架构

```mermaid
flowchart LR
    Entry["Web 多页前端 / REST API / 只读 MCP"] --> GuardIn["输入护栏与预算控制"]
    GuardIn --> Agent["探索问答 Agent<br/>(离线基线 / LangGraph)"]
    GuardIn --> Workflow["科研报告工作流<br/>(双审批 / SSE / 取消与重试)"]
    Workflow <--> Worker["独立 Report Worker<br/>(LangGraph PostgresSaver)"]
    Agent --> Tools["统一强 Schema 工具注册表<br/>(仅参数化白名单)"]
    Workflow --> Tools
    Tools --> Neo4j[("Neo4j 图谱<br/>Core / Evidence / Identity / Text")]
    Agent --> GuardOut["引用 / 数值 / 符号 / Judge 核验"]
    Workflow --> GuardOut
    Workflow --> Audit[("审计与状态账本<br/>SQLite / PostgreSQL")]
    Agent -. "脱敏概要" .-> Audit
    Agent -. "可选" .-> LLM["OpenAI 兼容模型 / Rerank"]
    Tools -. "可选 OTLP" .-> Obs["OpenTelemetry / Langfuse"]
    GuardOut --> Entry
```

---

## 完成度与验证边界

项目坚持**如实区分“代码/合成验收”与“真实数据/模型正式评测”**，不将开发回归通过率冒充独立问答准确率：

| 模块 | 当前状态 | 实测口径与待完成边界 |
| --- | --- | --- |
| **核心图谱、来源证据、身份解析与实体详情** | 已完成 | 真实 Neo4j 5.26 快照全量对账与回归已验证；支持 `ReadContext` 固定版本与 10 个独立功能页面 |
| **确定性工具与离线性能** | 已完成 | 默认回归 `231 passed`（未开启可选外部集成库用例时），离线评估 `17/17`；真实快照 6 类离线负载 600 次 A/B 实测 P95 由 90.9 ms 降至 71.7 ms（`-21.1%`），见 [工具性能对照](docs/agent-tool-read-benchmark.md) |
| **LangGraph 问答与报告后台 Worker** | 工程完成 | 已完成隔离 PostgreSQL 进程崩溃恢复矩阵、退避重试、取消、实时 SSE、并发 Worker 与单次自修复回环；真实外部 LLM 端到端效果待验收 |
| **图约束混合检索、重排与模型摘编** | 工程完成 | 已在隔离 Neo4j 合成图与小规模公开文本（24 题开发验证）跑通；大规模真实语料发布与正式 5 组消融待完成 |
| **增量 PDF 暂存与关系冲突审核** | 合成闭环已验 | 已打通真实 Docling 文字层解析、PostgreSQL 关系审核与隔离 Neo4j 两版撤回传播；生产图增量发布与独立审核前端待做 |
| **只读 MCP `stdio` 与 OTLP 可观测** | 本地已联调 | MCP SDK 1.30.0 `stdio` 14 个工具与切版回读已过合成验收；OTLP Protobuf 本机线协议已验，Docker Compose + Langfuse UI 联合健康验收待跑 |
| **独立分层盲评** | 工具链就绪 | 保留集预检、批量试跑、盲评与分层评分脚本均已落地；80–120 题独立人工保留集正式评测待运行，详见 [正式评测交接](docs/formal-evaluation.md) |

---

## 快速开始

### 1. 环境安装

需要 **Python 3.12+**。基础环境不依赖外部模型或数据库：

```bash
git clone https://github.com/Liubailu-code/EthnoMedone.git
cd EthnoMedone

python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows PowerShell
# .venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

按需安装可选扩展（[pyproject.toml](pyproject.toml)）：

| Extra | 用途 |
| --- | --- |
| `.[research]` | 启用 `/api/research` 的 LangGraph 联网编排模式 |
| `.[postgres]` | 使用 PostgreSQL 存储报告账本、审批与事件流 |
| `.[worker]` | 启用基于 LangGraph `PostgresSaver` 的独立报告 Worker |
| `.[observability]` | 启用 OpenTelemetry OTLP/HTTP 脱敏遥测导出 |
| `.[mcp]` | 启动本地只读 MCP `stdio` 服务 |
| `.[ingest]` / `.[ingest-layout]` | 使用 Docling 解析 PDF 文字层 / 含版面权重 |
| `.[industrial]` | 一次性安装 LangGraph + MCP + OTel API |

### 2. 五分钟跑通离线合成 Demo

仓库内置的演示库完全由脚本本地合成，仅用于功能体验与测试，不代表真实科研数据：

```bash
python scripts/create_demo.py
```

启动服务（Linux / macOS）：

```bash
export ETHNOMED_BACKEND=sqlite-baseline
export ETHNOMED_DB=data/ethnomedone.sqlite
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

启动服务（Windows PowerShell）：

```powershell
$env:ETHNOMED_BACKEND = "sqlite-baseline"
$env:ETHNOMED_DB = "data/ethnomedone.sqlite"
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

打开浏览器访问 `http://127.0.0.1:8000` 即可浏览全部页面；接口文档见 `/docs`，存活与就绪探针分别为 `/api/health` 与 `/api/ready`。

### 3. 连接 Neo4j 与可选伴生服务

使用合成 Neo4j 容器快速启动：

```bash
export NEO4J_PASSWORD=change-me-for-local-dev
docker compose up --build
```

如需本地拉起 PostgreSQL 或完整观测栈（Langfuse v3、ClickHouse、Redis、MinIO、隔离 Neo4j），可参考 [`compose.dev.yaml`](compose.dev.yaml) 与 [`.env.example`](.env.example)。Windows 下可使用辅助脚本：

```powershell
./scripts/dev_stack.ps1 -Action Up
./scripts/dev_stack.ps1 -Action Up -Full
./scripts/dev_stack.ps1 -Action Status
./scripts/dev_stack.ps1 -Action Down
```

> 应用不会自动加载 `.env` 文件，请在 Shell 或进程管理器中显式注入环境变量，切勿提交真实密钥。

#脚本可通过 `python scripts/ethnomed.py` 按用途浏览。用 `python scripts/ethnomed.py eval evaluate.py` 运行离线开发回归，原有脚本路径也可直接执行。核心依赖导出至 `requirements-lock.txt`，扩展使用 `uv sync --locked --extra <扩展名>`。

[合成规模评测](docs/synthetic-scale-benchmark.md)记录了隔离 Neo4j 上 2,400 条切片、100 道开发题及五组检索消融。

## 4. 按需开启高级模式

- **联网探索问答**：安装 `.[research]` 并配置 `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY`。若需允许发送已审核摘录，需单独开启 `ETHNOMED_TEXT_RETRIEVAL=1` 与 `ETHNOMED_AGENT_TEXT_SHARING=1`；如需独立 Judge，另行配置 `ETHNOMED_EVIDENCE_JUDGE=1` 与 `EVIDENCE_JUDGE_*`（详见 [可观测性与护栏说明](docs/observability.md)）。
- **后台报告 Worker**：安装 `.[worker]`，在 API 与 Worker 进程配置相同的 `ETHNOMED_AUDIT_DATABASE_URL` 和图库环境变量，在 API 设置 `ETHNOMED_REPORT_ENGINE=langgraph`，并独立运行：
  ```bash
  python scripts/run_report_worker.py --workers 4
  # 仅扫描推进一轮后退出：
  python scripts/run_report_worker.py --once
  ```
- **本地只读 MCP**：先跑 `python scripts/mcp_smoke.py` 查看工具契约，安装 `.[mcp]` 后以 `python -m app.mcp_server` 启动 `stdio` 服务（详见 [MCP 接入说明](docs/mcp-stdio.md)）。

---

## 前端页面与核心接口

前端按功能拆分为独立页面，导航、页尾与发布版本上下文保持一致：

| 页面路径 | 功能职责 |
| --- | --- |
| `/` | 项目概览、快照统计与快捷检索入口 |
| `/herbs.html`、`/entity.html` | 药材列表与药材/成分/靶点统一实体详情 |
| `/graph.html` | 起点选择、两跳路径与预算局部子图探索 |
| `/compare.html`、`/reverse.html` | 药材共同成分对比、靶点反查药材 |
| `/ask.html` | 离线/联网证据问答、歧义澄清与引用核对 |
| `/reports.html`、`/report-review.html` | 科研报告发起、进度订阅、双审批与 JSON 导出 |
| `/sources.html` | 关系来源台账与版本化引用回读 |

常用 REST 接口概览：

| 分组 | 代表端点 |
| --- | --- |
| **图谱与溯源** | `GET /api/graph/resolve`、`GET /api/graph/herbs/{id}/compounds`、`GET /api/graph/compare`、`GET /api/graph/targets/{id}/herbs`、`GET /api/graph/herbs/{id}/subgraph`、`GET /api/graph/relations/{id}/evidence`、`GET /api/graph/evidence/{record_id}` |
| **混合检索** | `GET/POST /api/retrieve`（需显式开启 `ETHNOMED_TEXT_RETRIEVAL=1`） |
| **智能问答** | `POST /api/research`（推荐，支持 `offline / llm / auto`）、`POST /api/ask`（历史兼容） |
| **报告工作流** | `POST /api/workflows/reports`、`GET /api/workflows/reports/options`、`POST /api/workflows/reports/{run_id}/resume`、`POST /api/workflows/reports/{run_id}/scope-approval`、`POST /api/workflows/reports/{run_id}/final-approval`、`POST /api/workflows/reports/{run_id}/{gate}-rejection`、`POST /api/workflows/reports/{run_id}/retry-draft`、`POST /api/workflows/reports/{run_id}/cancel`、`GET /api/workflows/{run_id}/events/stream` |
| **暂存与探针** | `POST /api/workflows/ingest/stage`（默认关闭，需配置 `ETHNOMED_INGEST_ROOT`）、`GET /api/health`、`GET /api/ready`、`GET /api/stats` |

请求示例：

```bash
curl -X POST http://127.0.0.1:8000/api/research \
  -H "Content-Type: application/json" \
  -d '{"question":"H0003668有哪些成分？","mode":"offline","top_k":6}'
```

Python 直接调用示例：

```python
from app.interactive_agent import InteractiveResearchAgent
from app.workflows import ResearchReportWorkflow

answer = InteractiveResearchAgent().run("H0003668有哪些成分？", mode="offline")

workflow = ResearchReportWorkflow()
state = workflow.start("比较两味候选药材的成分与靶点证据", subjects=["H0003668", "H0001115"])
state = workflow.advance(state["run_id"])
```

---

## 测试、语料脚本与文档导航

### 本地验证命令

```bash
python -m pytest -q
python scripts/evaluate.py
python scripts/mcp_smoke.py
```

其他常用 CLI：

```bash
# 运行本地报告工作流 CLI
python scripts/run_research_workflow.py "黄芩的科研证据" H0003668

# 本地语料切片与完整性校验（仅写入本地忽略的 staging 目录，不自动发布）
python scripts/chunk_corpus.py path/to/licensed/source --output data/ingest-staging/corpus-v1
python scripts/chunk_corpus.py data/ingest-staging/corpus-v1 --verify

# PubMed 公开摘要断点采集（需在环境变量设置 NCBI_EMAIL）
python scripts/fetch_publications.py 'ethnobotany[Title] AND hasabstract' --retmax 20 --output data/ingest-staging/pubmed.json
```

### 延伸文档

- 实施总表与架构边界：[产品完整实现规划](docs/产品完整实现规划.md)、[Agent 与 Workflow 实施记录](docs/agent_workflow_implementation.md)、[详细升级路线](implementation_plan.md)
- 文本发布与混合检索：[文本发布与外发契约](docs/text-release.md)、[公开文本开发验证](docs/public-text-validation.md)
- 容错、可观测与 MCP：[Worker 故障恢复矩阵](docs/report-worker-recovery.md)、[可观测性与研究审计](docs/observability.md)、[只读 MCP 接入说明](docs/mcp-stdio.md)
- 增量入库与评测：[PDF 暂存说明](docs/pdf-staging.md)、[PDF 关系候选审核](docs/pdf-relation-review.md)、[合成两版发布复现](docs/synthetic-pdf-relation-release.md)、[正式保留集评测协议](docs/formal-evaluation.md)

---

## 数据与合规边界

- 仓库**不包含**任何私有数据集、原始书籍、数据库备份、向量缓存、运行日志或真实凭据。
- 使用自有授权数据或公开 API（如 NCBI PubMed）采集语料时，需遵守对应来源的许可条款、速率限制与署名要求；所有暂存内容必须经显式审核清单核验后方可由管理员脚本发布。
- 第三方前端字体与素材请查看 `web/assets/` 下的许可声明。

---

## 目录结构

```text
app/       FastAPI 应用、Neo4j 读层与工具注册表、LangGraph Agent/Worker、护栏、审计与 MCP
scripts/   合成演示生成、语料切片/采集/发布、报告 Worker、性能基准与评测脚本
tests/     单元测试、双后端审计与故障恢复、合成图/MCP 集成回归
web/       多页静态前端与视觉主题资源
docs/      架构方案、实施边界、验收记录与运维手册
```

---

## 参与贡献

欢迎提交 Issue 或 Pull Request，请遵循以下约定：
1. 任何行为改动都补充对应测试，提交前运行 `python -m pytest -q`。
2. 严禁提交真实数据集、原始典籍、本地数据库、运行产物或 API 密钥。
3. 保持图查询全部走参数化白名单工具，不放开自由 SQL / Cypher，并保留科研与临床安全边界。
