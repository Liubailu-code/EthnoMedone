# EthnoMedOne

[![CI](https://github.com/Liubailu-code/EthnoMedone/actions/workflows/check.yml/badge.svg)](https://github.com/Liubailu-code/EthnoMedone/actions/workflows/check.yml)
![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)
![Neo4j 5.26](https://img.shields.io/badge/Neo4j-5.26.34-008CC1?logo=neo4j&logoColor=white)
![PydanticAI](https://img.shields.io/badge/PydanticAI-2.80.0-E92063)
![Temporal](https://img.shields.io/badge/Temporal-1.38.0-111827)

**面向民族药与网络药理学研究的可追溯知识图谱与科研工作流平台。**  
*An evidence-grounded knowledge graph, hybrid retrieval, and durable workflow platform for ethnomedicine and network pharmacology research.*

[核心能力](#核心能力) · [系统架构](#系统架构) · [实测表现与验收边界](#实测表现与验收边界) · [快速开始](#快速开始) · [页面与接口](#前端页面与核心接口) · [测试与文档](#测试常用脚本与文档导航)

---

在民族药与网络药理学调研中，研究者常面临跨库手工查表、同名异物错配、万级关联路径难以筛选、文本语料与结构化证据割裂，以及大模型问答无法溯源等痛点。**EthnoMedOne** 将**版本化 Neo4j 知识图谱**、**图约束混合检索**、**受控多步问答 Agent（离线确定性 / PydanticAI）**与**带双人工审批门禁的 Temporal 科研报告工作流**整合到同一套 FastAPI 应用中，使每条结论都能回读到固定的发布版本与原始来源记录。

主业务以 **Neo4j** 为核心在线图数据库，**默认离线、零密钥可运行**。仓库内置可本地生成的两版合成图谱，无需私有数据或外部模型凭据即可完整体验实体消歧、共同成分求交、证据溯源与双审批报告；联网大模型问答、向量混合检索、Temporal 后台 Worker、只读 MCP 与 OTLP 可观测均按需显式启用。

> [!NOTE]
> **研究边界声明**：本项目仅用于科研数据探索与证据溯源，不提供医疗诊断、处方或个人用药建议。图谱关联、活性汇总与文本共现均不代表药效、因果机制或临床疗效；身份匹配等级（A / B / C）仅表示实体对齐元数据，不代表临床或实验证据强度。

---

## 核心能力

### 1. 版本化 Neo4j 知识图谱与证据溯源
- **多层隔离与固定读取上下文（`ReadContext`）**：图谱按 `core`（核心结构）、`evidence`（来源证据）、`identity`（名称与标识解析）、`profile`（结构化档案）与 `text`（审核文本）独立版本发布。每次查询、分页续读与跨页跳转均携带固定上下文，避免版本切换导致结果漂移。
- **全量数据对账口径**：基于已发布研究快照完成 **131,019 个核心实体**（4,429 味药材、109,050 个成分、17,540 个靶点）、**508,092 条直接关系**（415,233 条药材–成分、92,859 条成分–靶点）、**919,438 条来源定位**、**201,211 条名称记录**、**903,407 条外部标识**及 **113,479 条实体档案**的逐项指纹与数量对账。
- **严格参数化白名单工具**：所有图查询封装于统一强 Schema 工具注册表，支持同名歧义澄清（多候选绝不静默选第一条）、两药共同成分求交、靶点反查、关系来源回读与预算局部子图（后端限 80 节点 / 150 边），**严禁模型生成或执行任意 Cypher / SQL**。

### 2. 图约束混合检索与显式外发治理
- **受控文本发布**：文献切片经敏感临床段落隔离（`clinical_restricted`）与人工审核清单（`CorpusReview`）校验后发布至独立 `TextState`，向量节点（`ChunkEmbedding`）与文本投影解耦。
- **自适应混合召回**：支持 CJK 全文词法、稠密向量与 RRF 融合，并可叠加外部或本地重排；小候选池（`≤ 200`）采用精确余弦，大范围采用有界 ANN 过采样并显式返回 `coverage_warnings`，终排后可按 1 跳图关系回填来源台账。
- **分级外发开关**：文本检索（`ETHNOMED_TEXT_RETRIEVAL`）、问答文本共享（`ETHNOMED_AGENT_TEXT_SHARING`）、问题向量编码（`ETHNOMED_QUERY_EMBEDDING_ENABLED`）、外部重排（`ETHNOMED_RERANK_ENABLED`）与报告摘编（`ETHNOMED_REPORT_DRAFT_SHARING`）分别独立授权，默认全部关闭，异常时不静默回退。

### 3. 受控科研问答（离线基线 / PydanticAI）
- **双引擎同契约（`/api/research`）**：默认走离线确定性工具路径；显式配置 `ETHNOMED_RESEARCH_ENGINE=pydanticai` 后启用 **PydanticAI 2.80.0** Agent，复用同一工具注册表与 `ReadContext`。
- **多层护栏与结构化校验**：服务端强制执行调用次数、Token 与费用滑窗预算；输出经强 Schema、引用白名单、数值与活性比较符（如 `<`、`≤`）一致性校验及受限 `ModelRetry`（最多 1 次修复），可选接入独立 Evidence Judge 复核，越界或证据不足时返回稳定错误码与结构化拒答。

### 4. 可恢复双审批报告工作流（Temporal + PostgreSQL）
- **状态机与双门禁**：完整覆盖 `created → resolving → collected → scope_pending → drafting → final_pending → completed`（及 `rejected / cancelled / failed`），通过内容哈希绑定**范围审批**与**终审**两道人工门禁。
- **持久化恢复与并发保护**：Workflow 仅保存轻量控制状态，所有外部读写与图查询由带 `operation_key` 幂等提交的 Activity 执行；审批接口结合账本版本、内容哈希与 Temporal Update 在并发竞态下返回确定 `HTTP 409`；实时进度通过 SSE 推送并支持 `Last-Event-ID` 断点续读，Worker 强退重启后由 Temporal Event History + PostgreSQL 审计账本无缝续跑。

### 5. 增量入库审核、只读 MCP 与脱敏可观测
- **可控增量入库**：提供 JSON/Markdown 切片校验、PubMed 限速断点摘要采集、Docling PDF 文字层/表格暂存，以及基于 PostgreSQL 的命名空间隔离关系候选审核（`accept / reject / withdraw`）与两版发布撤回传播。
- **只读 MCP `stdio` 服务**：`python -m app.mcp_server` 复用同一白名单工具注册表，向本机 MCP 客户端暴露最多 14 个只读工具与 `ethnomedone://releases/current` 版本资源，默认隐藏文本检索工具直至显式授权。
- **脱敏审计与 OTLP 可观测**：`/api/research` 持久化脱敏执行概要；可选开启 OTLP/HTTP 导出对接自托管 Langfuse，仅上报阶段、耗时、引用数、护栏码与用量元数据，不外泄原始摘录或密钥。

---

## 系统架构

```mermaid
flowchart LR
    Entry["多页 Web 前端 / REST API / 只读 MCP"] --> GuardIn["输入护栏、写鉴权与预算控制"]
    GuardIn --> Offline["离线确定性工具流<br/>(默认)"]
    GuardIn --> Agent["PydanticAI 科研 Agent<br/>(按需启用)"]
    GuardIn --> Workflow["科研报告工作流<br/>(双审批 / SSE / 取消与重试)"]
    Workflow <--> Worker["Temporal Worker<br/>(Workflow + 幂等 Activity)"]
    Offline --> Tools["统一强 Schema 工具注册表<br/>(仅参数化白名单)"]
    Agent --> Tools
    Worker --> Tools
    Tools --> Neo4j[("Neo4j 5.26 版本化图谱<br/>Core / Evidence / Identity / Profile / Text")]
    Agent --> GuardOut["引用 / 数值 / 符号 / Judge 核验"]
    Worker --> GuardOut
    Worker --> Audit[("审计与状态账本<br/>PostgreSQL / SQLite")]
    Agent -. "脱敏执行概要" .-> Audit
    Agent -. "可选" .-> LLM["OpenAI 兼容模型 / Embedding / Rerank"]
    Tools -. "可选 OTLP/HTTP" .-> Obs["OpenTelemetry / Langfuse"]
    GuardOut --> Entry
```

---

## 实测表现与验收边界

本项目严格区分**代码与合成环境验收**、**真实快照离线性能基准**与**真实语料/外部模型正式评测**，不将开发回归通过率或合成消融指标表述为独立问答准确率。

### 模块完成度与边界

| 模块 | 当前状态 | 已验证范围与待完成边界 |
| --- | --- | --- |
| **核心图谱、来源证据、身份解析与实体档案** | 已完成 | 真实 Neo4j 5.26 快照全量属性指纹与关系对账已通过；支持 `ReadContext` 跨页固定版本与 113,479 条实体详情 |
| **确定性图工具与离线性能** | 已完成 | 本机隔离集成回归（Neo4j 5.26 + PG 17 + Temporal）`273 passed, 7 skipped`，SQLite 历史子集评估 `17/17`（合成库 `9/9`）；真实快照 600 次本地 A/B 见下表 |
| **PydanticAI 问答与 Temporal 报告 Worker** | 本机集成已验 | 已在隔离 Temporal + PostgreSQL 上验证 Worker 强退重放、并发审批 409、Activity 幂等与 SSE 断点续传；真实外部模型效果与费用待正式验收 |
| **图约束混合检索、重排与模型摘编** | 开发/合成已验 | 已完成 2,400 条合成切片 40 题五组消融、100 题合成工程流程核对及 24 题公开历史文本开发验证；大规模授权真实语料发布待完成 |
| **PDF 暂存与关系冲突审核** | 合成闭环已验 | 已打通 Docling 文字层解析、PostgreSQL 命名空间审核队列、Web 审核页与隔离 Neo4j 两版撤回传播；生产图增量发布待验收 |
| **只读 MCP `stdio` 与 OTLP 可观测** | 本地已联调 | MCP SDK 1.30.0 `stdio` 14 个工具与跨版回读已过合成验收；OTLP Protobuf 脱敏线协议本机已验，完整 Compose + Langfuse + 远程 CI 联跑待验收 |
| **独立人工分层盲评** | 工具链就绪 | 保留集预检、试跑、盲评与分层评分脚本已就绪；80–120 题独立人工保留集正式评测待运行（见 [正式评测协议](docs/formal-evaluation.md)） |

### 关键实测数据（附口径说明）

**1. 真实快照离线图工具读取优化 A/B**（真实已发布 Neo4j 快照、6 类负载、每侧 300 次共 600 次本地离线计时，答案与引用 100% 一致，详见 [性能报告](docs/agent-tool-read-benchmark.md)）：

| 真实离线负载 | 采样数（每侧） | P50（优化前 → 后） | P95（优化前 → 后） | P95 降幅 |
| --- | ---: | ---: | ---: | ---: |
| 药材成分查询（复用分页与总数） | 150 | 34.26 → 26.02 ms | 44.01 → 32.69 ms | **-25.7%** |
| 两药共同成分（批量 ID 存在性校验） | 150 | 74.63 → 57.79 ms | 95.21 → 77.68 ms | **-18.4%** |
| 六类负载等权合并 | 300 | 49.15 → 37.27 ms | 90.94 → 71.72 ms | **-21.1%** |

**2. 2,400 条合成切片五组检索消融**（隔离 Neo4j、384 维 MiniLM CPU ONNX 向量、量化 Cross-Encoder、40 道固定合成检索题；仅用于检索路径对比，非独立问答准确率，详见 [消融与评测报告](docs/消融与评测报告_20261211.md)）：

| 检索方法 | Recall@5 | nDCG@10 | MRR@5 | P50 ms | P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| 词法（CJK 全文） | 100.0% | 1.000 | 1.000 | 26.42 | 38.49 |
| 稠密向量 | 52.5% | 0.454 | 0.388 | 55.62 | 68.65 |
| RRF（未约束） | 77.5% | 0.728 | 0.713 | 60.18 | 71.94 |
| 图约束 RRF | 82.5% | 0.805 | 0.776 | 29.29 | 34.07 |
| 图约束 RRF + 本地重排 | 85.0% | 0.859 | 0.850 | 71.51 | 84.10 |

> 在该合成检索集上，图约束 RRF 较未约束 RRF 的 Recall@5 提升 **+5.0 pp**，同时 P50 延迟降低 **30.89 ms**；叠加本地重排后 Recall@5 再提升 **+2.5 pp**（nDCG@10 升至 `0.859`），伴随 CPU 重排延迟增加。

---

## 快速开始

### 方式一：合成 Neo4j 完整演示（推荐，Docker Compose）

只需安装 Docker 与 Compose，即可在独立数据卷中自动生成并发布两版合成图谱（3 味合成药材、2 个成分、1 个靶点，默认激活第一版），无需私有数据或任何 API Key：

```bash
git clone https://github.com/Liubailu-code/EthnoMedone.git
cd EthnoMedone
NEO4J_PASSWORD=change-me-for-local-dev docker compose up --build
```

Windows PowerShell：

```powershell
$env:NEO4J_PASSWORD = "change-me-for-local-dev"
docker compose up --build
```

启动完成后：
- 访问首页：[http://127.0.0.1:8000/](http://127.0.0.1:8000/)（健康/就绪检查 `GET /api/ready`，OpenAPI 文档 `/docs`）。
- **四步快速体验**：
  1. **消歧与图谱**：在「本草探索」搜索 `同名药`，确认选择 `合成甲药`，查看实体档案与局部图。
  2. **共同成分与溯源**：在「关联分析」对比 `合成甲药（H0000001）` 与 `合成乙药（H0000002）`，打开来源抽屉核对固定版本与原始记录。
  3. **证据问答与护栏**：在「证据问答」提问 `合成甲药有哪些成分？` 核对引用；输入 `推荐儿童剂量` 体验临床越界拒答。
  4. **双审批报告**：在「科研报告」填入上述两个药材 ID，依次完成范围审批、终审并导出 JSON。

### 方式二：Python 本地运行（历史 SQLite 基线）

需要 Python 3.12+，适合在无 Docker 环境下验证药材查询、离线问答与引文回读（图谱局部视图与完整工作流演示请使用方式一）：

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
python scripts/create_demo.py --output data/sqlite-demo.sqlite
export ETHNOMED_BACKEND=sqlite-baseline
export ETHNOMED_DB=data/sqlite-demo.sqlite
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> Windows 激活虚拟环境使用 `.venv\Scripts\Activate.ps1`，并用 `$env:ETHNOMED_BACKEND = "sqlite-baseline"`、`$env:ETHNOMED_DB = "data/sqlite-demo.sqlite"` 设置环境变量。

### 方式三：按需启用扩展能力

推荐使用 `uv sync --locked --extra <扩展名>` 安装锁定依赖，完整环境变量模板见 [`.env.example`](.env.example)，本地 PostgreSQL / Temporal / Langfuse 编排见 [`compose.dev.yaml`](compose.dev.yaml)：

| 扩展名 | 用途 | 核心依赖 |
| --- | --- | --- |
| `.[dev]` | 测试、代码规范、类型与安全审计 | `pytest`、`ruff`、`mypy`、`pip-audit` |
| `.[research]` | PydanticAI 联网科研问答 | `pydantic-ai-slim[openai]==2.80.0` |
| `.[postgres]` | PostgreSQL 审计账本与关系审核 | `psycopg[binary,pool]` |
| `.[temporal]` | Temporal 持久化报告 Worker + PostgreSQL | `temporalio==1.38.0`、`psycopg` |
| `.[observability]` | 脱敏 OTLP/HTTP 链路导出（对接 Langfuse） | `opentelemetry-sdk`、`otlp-proto-http` |
| `.[mcp]` | 本机只读 MCP `stdio` 服务 | `mcp>=1.26,<2` |
| `.[ingest]` / `.[ingest-layout]` | Docling PDF 文字层解析 / 含版面权重 | `docling-slim` / `docling` |

- **启用 PydanticAI 联网问答**：安装 `.[research]`，设置 `ETHNOMED_RESEARCH_ENGINE=pydanticai` 及 `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY`。如需向模型发送已审核摘录，额外开启 `ETHNOMED_TEXT_RETRIEVAL=1` 与 `ETHNOMED_AGENT_TEXT_SHARING=1`；如需独立 Judge，另行配置 `ETHNOMED_EVIDENCE_JUDGE=1` 与 `EVIDENCE_JUDGE_*`（见 [可观测与护栏说明](docs/observability.md)）。
- **启用 Temporal 后台报告 Worker**：安装 `.[temporal]`，启动本地 Temporal 服务（`temporal server start-dev` 或启用 `compose.dev.yaml` 的 `temporal` profile），为 API 与 Worker 配置一致的 Neo4j、`ETHNOMED_AUDIT_DATABASE_URL`、`ETHNOMED_TEMPORAL_*` 与 `ETHNOMED_REPORT_ENGINE=temporal`，然后启动：
  ```bash
  python scripts/run_report_worker.py --workers 4
  ```
- **启用本地只读 MCP**：先执行 `python scripts/mcp_smoke.py` 校验工具契约，安装 `.[mcp]` 后以 `python -m app.mcp_server` 作为 `stdio` 子进程启动（见 [MCP 接入说明](docs/mcp-stdio.md)）。

---

## 前端页面与核心接口

多页静态前端采用离线零 CDN 设计（严格 `Content-Security-Policy: 'self'`），使用宣纸白 / 朱砂红 / 暖金视觉体系与本地思源宋体，顶栏与页尾统一并跨页透传发布版本上下文：

| 页面路径 | 功能职责 |
| --- | --- |
| `/` | 项目概览、快照统计与快捷检索入口 |
| `/herbs.html`、`/graph.html` | 本草探索（名称/别名/ID 检索、化学成分、两跳路径与预算局部子图） |
| `/compare.html`、`/reverse.html` | 关联分析（两药共同成分精确求交、靶点反查药材与分页） |
| `/entity.html` | 药材 / 成分 / 靶点统一实体档案与互跳 |
| `/ask.html` | 离线/联网证据问答、同名歧义澄清、引用回读与执行轨迹 |
| `/reports.html`、`/report-review.html` | 科研报告发起、SSE 进度订阅、范围/终审双审批与 JSON 导出 |
| `/sources.html`、`/relation-review.html` | 关系来源台账、指定版本引用回读与 PDF 关系候选审核 |

### 常用 REST API

| 分组 | 代表端点 |
| --- | --- |
| **图谱与溯源** | `GET /api/graph/resolve`、`GET /api/graph/herbs/{id}/compounds`、`GET /api/graph/compare`、`GET /api/graph/targets/{id}/herbs`、`GET /api/graph/herbs/{id}/subgraph`、`GET /api/graph/relations/{id}/evidence`、`GET /api/graph/evidence/{record_id}` |
| **混合检索** | `GET/POST /api/retrieve`（默认关闭，需显式设置 `ETHNOMED_TEXT_RETRIEVAL=1`） |
| **智能问答** | `POST /api/research`（推荐，支持 `offline / llm / auto`）、`POST /api/ask`（历史兼容） |
| **报告工作流** | `POST /api/workflows/reports`、`GET /api/workflows/reports/options`、`POST /api/workflows/reports/{run_id}/resume`、`POST /api/workflows/reports/{run_id}/scope-approval`、`POST /api/workflows/reports/{run_id}/final-approval`、`POST /api/workflows/reports/{run_id}/{gate}-rejection`、`POST /api/workflows/reports/{run_id}/retry-draft`、`POST /api/workflows/reports/{run_id}/cancel`、`GET /api/workflows/{run_id}/events/stream` |
| **入库与探针** | `POST /api/workflows/ingest/stage`（默认关闭，需配置 `ETHNOMED_INGEST_ROOT`）、`GET /api/health`、`GET /api/ready`、`GET /api/stats` |

### 调用示例（基于方式一合成 Neo4j 数据）

REST 调用：

```bash
curl -X POST http://127.0.0.1:8000/api/research \
  -H "Content-Type: application/json" \
  -d '{"question":"合成甲药有哪些成分？","mode":"offline","top_k":6}'
```

Python 直接调用：

```python
from app.interactive_agent import InteractiveResearchAgent
from app.workflows import ResearchReportWorkflow

answer = InteractiveResearchAgent().run("合成甲药有哪些成分？", mode="offline")

workflow = ResearchReportWorkflow()
state = workflow.start("比较两味候选药材的成分与靶点证据", subjects=["H0000001", "H0000002"])
state = workflow.advance(state["run_id"])
```

---

## 测试、常用脚本与文档导航

### 本地验证与质量门禁

```bash
# 单元测试与集成回归（开启 Neo4j/Temporal 测试需对应环境变量）
python -m pytest -q

# 代码风格与类型检查
ruff check app scripts tests
mypy

# SQLite 开发评估与 MCP 契约冒烟
ETHNOMED_DB=data/sqlite-demo.sqlite python scripts/evaluate.py
python scripts/mcp_smoke.py
```

### 常用 CLI 脚本

```bash
# 运行本地确定性报告工作流
python scripts/run_research_workflow.py "合成甲药的科研证据" H0000001

# 语料切片与完整性校验（仅写入忽略目录，不自动发布）
python scripts/chunk_corpus.py path/to/licensed/source --output data/ingest-staging/corpus-v1
python scripts/chunk_corpus.py data/ingest-staging/corpus-v1 --verify

# PubMed 公开摘要断点采集（需配置环境变量 NCBI_EMAIL）
python scripts/fetch_publications.py 'ethnobotany[Title] AND hasabstract' --retmax 20 --output data/ingest-staging/pubmed.json
```

### 文档导航

- **评测与性能报告**：[消融与评测报告（2026-12-11）](docs/消融与评测报告_20261211.md) · [图工具读取优化 A/B 报告](docs/agent-tool-read-benchmark.md)
- **架构与实施记录**：[产品实施总表](docs/产品完整实现规划.md) · [Neo4j 路线 A 架构方案](docs/路线A_Neo4j架构方案_20261126.md) · [PydanticAI / Temporal 迁移记录](docs/后续实施计划_PydanticAI-Temporal.md) · [Agent 与 Workflow 实施记录](docs/agent_workflow_implementation.md) · [图模型与字段字典](docs/图模型与字段字典.md)
- **混合检索与文本治理**：[文本发布与外发契约](docs/text-release.md) · [合成规模基准与消融说明](docs/synthetic-scale-benchmark.md) · [公开文本开发验证](docs/public-text-validation.md)
- **容错、可观测与 MCP**：[Temporal Worker 故障恢复矩阵](docs/report-worker-recovery.md) · [可观测性与研究审计](docs/observability.md) · [只读 MCP 接入与验收](docs/mcp-stdio.md)
- **增量入库与正式评测**：[PDF 暂存说明](docs/pdf-staging.md) · [PDF 关系候选审核](docs/pdf-relation-review.md) · [合成两版发布复现](docs/synthetic-pdf-relation-release.md) · [正式保留集评测协议](docs/formal-evaluation.md) · [保留集构造规范](docs/holdout-protocol.md)

---

## 目录结构

```text
app/        FastAPI 应用、Neo4j 版本化读层与白名单工具、PydanticAI Agent、Temporal 工作流、护栏、审计与只读 MCP
scripts/    合成图演示生成、全量导出/导入对账、语料切片/采集/发布、报告 Worker、性能基准与评测脚本
tests/      单元测试、双后端审计与 Temporal 故障恢复、合成图/混合检索/MCP/观测集成回归
web/        多页离线静态前端与自托管视觉主题资源
docs/       架构方案、数据对账、迁移记录、消融报告与运维验收文档
.github/    CI 质量门禁、锁文件一致性、容器烟测与 Neo4j/PostgreSQL 集成测试流水线
```

---

## 数据合规与参与贡献

- **仓库零敏感内容**：仓库**不包含**任何私有数据集、原始典籍、生产库备份、向量缓存、运行日志或真实 API 密钥。
- **外部语料合规**：使用自有授权文本或公开接口（如 NCBI PubMed）采集语料时，须遵守相应许可协议、速率限制与署名要求；暂存内容需经显式审核清单核验后方可由管理员脚本发布。
- **前端资源许可**：字体许可声明位于 `web/assets/FONT-LICENSE.txt`，使用前请遵守相应许可。

欢迎提交 Issue 或 Pull Request，请遵守以下约定：
1. 任何行为改动均需补充测试，提交前运行 `python -m pytest -q` 与 `ruff check app scripts tests`。
2. 严禁提交真实数据集、原始书籍、本地数据库文件、运行产物或任何凭据。
3. 保持所有图查询通过参数化白名单工具执行，不开放自由 SQL / Cypher，并严格保留科研与临床安全边界。
