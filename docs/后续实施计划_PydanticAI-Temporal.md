# EthnoMedOne 迁移记录与后续实验

更新日期为 2026-12-11。本文基于 `88a7a97` 的迁移前审计编写。Phase 0–2 已交付。Phase 3–5 保留为后续实验，当前交付范围以[产品实施总表](产品完整实现规划.md)为准。

## 已锁定决策

- 在线研究问答采用 PydanticAI。
- 长周期报告采用 Temporal Workflow、Activity、Signal 和 Query。
- Phrase 5 的 LoRA 蒸馏不纳入本轮交付。
- 默认模式继续离线可运行。联网模型、Temporal 服务、PostgreSQL、文本向量和外部重排都由显式配置开启。
- Neo4j 继续作为在线主图数据库。查询只能经过参数化白名单工具，模型不能生成或执行任意 Cypher 或 SQL。
- 原始来源、原数据库、密钥、运行日志和生成报告继续留在忽略目录。

PydanticAI 当前稳定版为 2.80.0，Temporal Python SDK 文档当前对应 1.38.0。实施时以官方稳定版本为起点，更新 `uv.lock` 并运行安全扫描。PydanticAI 2.80.0 同时包含近期安全修复，不能继续锁定 2.79.x 或更早版本。[PydanticAI 安装说明](https://ai.pydantic.dev/install/)，[PydanticAI 发布记录](https://github.com/pydantic/pydantic-ai/releases)，[Temporal Python 开发指南](https://docs.temporal.io/develop/python)

## 实施进展（2026-12-11）

- Phase 0–2 的引擎迁移已落地。离线为默认路径，联网问答显式启用 PydanticAI。Temporal 与 PostgreSQL 的隔离验收覆盖双审批、取消、Worker 强制退出、历史重放及 SSE 断点回读。
- 审批 HTTP 接口先校验账本版本、内容哈希和操作身份，再使用 Temporal Update 在竞态中返回确定的 HTTP 409。Signal 是异步入口，复用相同的 Workflow 命令校验。
- Phase 3 已暂存 300 篇 PubMed 摘要。字段预检、撤回标记核对和图谱候选链接已生成。语料发布、五组消融和 PROFILE 对照仍需逐条许可确认、链接复核和人工抽查。见 [PubMed 试点记录](sprint-a-validation.md#2026-12-11-pubmed-试点)。

## 审计后的基线（迁移前）

当前仓库已经具备以下工程基础。

- Neo4j 核心图、证据台账、身份解析、实体详情、固定 `ReadContext`、参数化工具和多页前端已经形成可运行基线。
- 图约束混合检索、外部重排、PDF 暂存、关系审核、MCP stdio、脱敏 OTLP 和独立评测脚本已经有代码或合成验证。
- LangGraph 仍存在于在线问答、报告 Worker、依赖项、配置、测试和文档中。它属于迁移对象，当前不能把 PydanticAI 或 Temporal 写成已经接入。
- 当前工作树的本地测试记录为 235 passed、43 skipped、1 个环境权限失败。失败发生在观测测试绑定本地端口时，沙箱阻止了 `127.0.0.1` 监听，不能当作代码回归通过。
- 真实 PubMed 语料、真实模型端到端效果、真实五组检索消融、正式保留集和 Compose 联合验收仍未形成正式评测指标。

以下基线数字只用于容量和验收设计。它们不构成问答准确率、药效结论或临床证据。

## 目标边界

```mermaid
flowchart LR
    API[FastAPI API] --> Guard[输入护栏与预算]
    Guard --> Offline[确定性离线工具]
    Guard --> PAI[PydanticAI Agent]
    Guard --> Start[启动 Temporal Workflow]
    Offline --> Tools[参数化白名单工具]
    PAI --> Tools
    Start --> WF[确定性 Workflow]
    WF --> Act[外部 Activity]
    Act --> Tools
    Act --> Audit[PostgreSQL 审计账本]
    WF --> Signal[审批与取消 Signal]
    Tools --> Neo4j[(Neo4j 图与文本发布)]
    PAI --> Verify[L1 符号核验与 L2 Judge]
    Verify --> API
```

Temporal Workflow 只负责确定性状态转换、等待、Signal、Query 和 Activity 调度。网络请求、LLM、Neo4j、PostgreSQL 和文件写入全部放进 Activity。Activity 允许重试，因此每个外部副作用必须带 `operation_key` 并在账本中幂等提交。Temporal 的 Event History 负责恢复执行，AuditStore 负责业务材料、审批哈希和 SSE 事件，两者通过 `workflow_id`、`run_id`、`operation_key` 和版本号关联。[Temporal Durable Execution](https://docs.temporal.io/durable-execution)，[Temporal Activity](https://docs.temporal.io/activities)

## Phase 0 迁移护栏

### 目标

先固定迁移契约，避免在线问答、后台报告和历史记录同时变更导致回归难以定位。

### 工作项

1. 在 `app/settings.py`、`app/config.py` 和 `.env.example` 定义 `offline`、`pydanticai` 和 `temporal` 的显式枚举。保留旧记录的 `langgraph` 字段读取能力，禁止新任务创建 `langgraph`。
2. 为报告状态增加 `workflow_id`、`temporal_run_id`、`engine_version` 和 `read_context`。历史报告仍能查看，审批动作必须检查当前契约版本。
3. 在 `pyproject.toml` 增加 `pydantic-ai-slim[openai]` 和 `temporalio` 独立 extras。依赖版本写入锁文件，CI 运行 `uv export`、`pip-audit`、`ruff`、`mypy`。
4. 建立迁移开关和回滚路径。开关只允许选择离线或 PydanticAI，Temporal 报告只在 Temporal 服务可用时启动。
5. 删除新路径对 `ContextVar`、`StateGraph`、`PostgresSaver` 和 `langgraph-checkpoint-postgres` 的依赖前，先保存 API 合同测试和历史数据只读测试。

### 验收

- 新任务不会写入 `langgraph` 引擎值。
- 离线工具、实体解析、证据回读和前端页面在未安装 PydanticAI 或 Temporal 时仍能运行。
- `pytest`、静态检查和依赖锁定检查完成。网络或端口受限的测试必须使用 fixture 或跳过条件，并在报告中说明。

## Phase 1 PydanticAI 在线研究问答

### 目标

替换 `app/interactive_agent.py` 的 LangGraph 单循环，保留 `/api/research` 的请求、响应、引用和拒答契约。

### 设计

1. 定义 `ResearchDeps`。字段包含固定 `ReadContext`、工具注册表、证据池、预算计数器、已审核文本查询句柄和请求审计句柄。
2. 定义 `ResearchClaimsOutput`、`VerifiedClaim`、`CitationRef` 和 `ResearchRefusal`。输出结构必须拒绝额外字段，引用只能来自本轮工具返回的白名单。
3. 使用 `Agent[ResearchDeps, ResearchClaimsOutput]` 注册现有确定性工具。工具负责实体解析、关系集合、来源回读和受范围约束的文本检索，模型不接触 SQL 或 Cypher 字符串。
4. 使用 `@agent.output_validator` 调用现有规则核验。引用不存在、实体未消歧、数字或比较符不一致、临床越界和证据不足都返回稳定错误码。用 `ModelRetry` 只允许 1 次受控修复，超过预算返回结构化拒答。[PydanticAI 输出校验](https://github.com/pydantic/pydantic-ai/blob/main/docs/output.md)，[PydanticAI 重试](https://github.com/pydantic/pydantic-ai/blob/main/docs/retries.md)
5. `UsageLimits`、请求超时、模型重试、工具调用次数、最大输出 token 和费用预算都由服务端设置。模型不能通过输出内容提高上限。
6. 观测只记录请求 ID、发布版本、工具名、耗时、token 用量、费用估算、护栏码和结果计数。原始问题只在本地审计开关明确开启时保存。

### 文件范围

- 修改 `app/interactive_agent.py`、`app/model_adapter.py`、`app/guards.py`、`app/observability.py`、`app/routers/research.py` 和 `app/settings.py`。
- 更新 `tests/test_research_agent_graph.py`，重命名为反映 PydanticAI 的测试文件，并加入 `TestModel` 或 `FunctionModel` 的确定性测试。
- 删除 `langgraph` 依赖、旧 Agent 图和旧 Worker 测试。历史迁移说明只保留一段，不在运行代码中保留备用引擎。

### 验收

- 精确关系查询、共同成分计数、引用回读和歧义澄清结果与迁移前合同一致。
- 模型输出包含未知引用、篡改数字、临床建议或同名未澄清实体时，最终结果为拒答或修复后的合法结构。
- 工具调用超过上限、模型超时、429、非法 JSON 和 Judge 不可用都有可解释结果。
- 离线模式不加载模型，联网模式未配置完整凭据时返回显式配置错误。

## Phase 2 Temporal 报告工作流

### 目标

把现有 `ResearchReportWorkflow` 和报告 Worker 迁移为一个可重放、可暂停、可取消的 Temporal Workflow。

### Workflow 状态

`created → resolving → collected → scope_pending → drafting → final_pending → completed`

终态包含 `rejected`、`cancelled` 和 `failed`。所有状态转换必须由 Workflow 或经审核的 Activity 产生，API 不直接修改状态字段。

### Workflow、Activity 和 Signal

1. Workflow 只保存小型状态，包括 `run_id`、固定 `ReadContext`、当前阶段、审批哈希、重试摘要和取消标记。
2. `resolve_entities`、`collect_graph_evidence`、`retrieve_reviewed_text`、`draft_report`、`validate_draft` 和 `append_audit_event` 定义为 Activity。每个 Activity 设置 Start-to-Close、Heartbeat 和 Schedule-to-Close 超时。
3. `submit_scope_decision`、`submit_final_decision`、`submit_clarification` 和 `cancel_report` 定义为 Signal。Workflow 使用 `wait_condition` 等待 Signal，等待期间不轮询外部服务。
4. API 先读取 AuditStore 的当前版本和内容哈希，再向对应 Workflow Handle 发送 Signal。旧哈希、旧版本或错误审批人返回 409，Signal 不改变状态。
5. 取消属于尽力而为。Activity 已发出的外部请求可能完成，但完成结果不能越过取消状态提交后续阶段。
6. Temporal Activity 重试按至少一次执行处理。`operation_key = run_id + stage + input_hash + read_context_hash` 作为唯一幂等键，重复 Activity 只能读回已提交结果。
7. Workflow 使用稳定的 `workflow_id` 防止重复创建。代码升级使用 Workflow versioning 或兼容分支，不能直接改变正在运行实例的事件解释。

### AuditStore 契约

- Temporal Event History 记录执行控制流。
- PostgreSQL AuditStore 记录报告材料、审批、工具摘要、事件序号和 SSE 游标。
- 所有写入带 `workflow_id`、`run_id`、`operation_key`、`version` 和 `read_context`。
- 事务提交后才发送 PostgreSQL 通知。通知丢失时 SSE 和 Worker 仍能通过游标或慢轮询恢复。
- 任何 Activity 失败、重试、未知结果和重复提交都写入脱敏事件。

### 测试和环境

- 单元测试覆盖每个状态转换、Signal 竞态、取消竞态、审批过期、重复 Activity 和重放兼容。
- Temporal SDK 测试使用 `WorkflowEnvironment.start_local` 或受支持的 time-skipping 环境。macOS ARM 不把旧版 Java time-skipping 作为强制前提，CI 在受支持架构运行 time-skipping，开发机使用本地服务或确定性 Activity mock。[Temporal Python 测试 API](https://python.temporal.io/temporalio.testing.WorkflowEnvironment.html)
- `compose.dev.yaml` 增加独立 `temporal` 和可选 `temporal-ui` profile。离线 API 不依赖这两个服务。

### 验收

- Worker 强制退出后，已完成 Activity 不重复产生业务记录，未完成 Activity 按策略重试。
- 范围审批和终审都绑定内容哈希、版本和固定读取上下文。
- Signal、取消、拒绝、重试、SSE 断点和历史报告回读均有自动化测试。
- Temporal UI、PostgreSQL 审计账本和 API 状态能够通过 `workflow_id` 互相定位。

## Phase 3 真实文本 GraphRAG

### 数据准入

1. 先做 200–500 篇 PubMed 摘要的受控试点。试点通过许可、字段完整性、实体链接和人工抽查后，再扩展到 2,000–5,000 篇。
2. 每个来源保存来源许可、采集日期、查询式、PubMed ID、摘要哈希、解析版本、切片版本、实体链接状态和撤回状态。原文和中间语料只写入忽略目录。
3. 文本发布必须绑定 `core_release_id`、`evidence_release_id`、`text_release_id`、chunker revision、embedding model revision 和语料 manifest hash。版本切换前运行孤儿、敏感字段和来源定位检查。
4. 人工审核样本独立于开发问题集。临床限制字段保持隔离，不把实体身份等级当成证据强度。

### Query-Adaptive 检索

1. 对共同成分、靶点反查和 `Herb → Compound → Target` 问题，先由白名单图工具计算实体锚点，再把锚点集合传给文本召回。
2. 词法召回、向量召回、RRF 和重排都在同一文本版本内执行。图结构改变候选范围时，结果中记录 `scope_entity_ids` 和覆盖率警告。
3. 图断言、活性观测和 PubMed 摘要按三元组对齐展示，保留结构数据库记录与文献共现的证据类型。
4. 小候选集使用精确余弦，大候选集使用有界 ANN 过采样。记录有效返回数，不能把未命中解释为不存在。
5. Neo4j 查询先保存 `EXPLAIN` 和 `PROFILE` 原始计划，再比较从 Chunk 扫描和从锚点实体反向遍历两种实现。对比 Rows、DB Hits、内存、P50、P95 和结果集合一致性。Neo4j 的 full-text 和 vector index 需要显式调用，不能假设 Cypher planner 自动选择。[Neo4j PROFILE 查询调优](https://neo4j.com/docs/cypher-manual/current/planning-and-tuning/query-tuning/)，[Neo4j SEARCH 语法](https://neo4j.com/docs/cypher-manual/current/cheat-sheet/)

### 验收

- 试点数据拥有可复核 manifest 和人工抽查记录，扩容前后版本可回读。
- 五组检索都使用同一题集、同一版本和同一延迟口径。组别为词法、稠密、RRF、图约束 RRF、图约束 RRF 加重排。
- 报告记录 Recall@5、nDCG@10、MRR@5、P50、P95、外部调用成本、覆盖率和失败首因，不预设提升百分比。
- PROFILE 报告能够证明优化前后查询计划和集合结果。

## Phase 4 三层核验与正式评测

### 核验层

- L1 检查引用白名单、实体消歧、数值、单位、比较符、计数和临床边界。
- L2 使用本地 ONNX NLI 或异构 Evidence Judge，对每条 claim 和证据片段输出 `supported`、`unsupported`、`contradicted` 或 `overstated`。
- L3 通过有界 `ModelRetry` 修复一次，仍不通过就返回 `abstained` 或 `refused`，保存拦截前摘要和最终结果的哈希。

### 题集和评分

正式保留集固定 100 题，每层 25 题，覆盖实体消歧、多跳集合、图文综合和越界拒答。题目、标注、图版本、文本版本、模型 revision 和运行日期写入 manifest。开发集和正式集通过脚本去重，正式集冻结后不用于提示词或阈值调参。

运行无核验基线和完整核验系统两组实验，保存原始模型输出、核验诊断、修复输出和最终响应。评分包括结构正确率、引用支持率、拒答正确率、幻觉拦截率、自修复挽回率和失败首因分布。任何指标都必须标记题集规模、模型、版本、日期和是否联网。

### 验收

- `scripts/check_holdout.py` 通过题目去重、版本存在性和引用白名单检查。
- `scripts/score_holdout.py` 生成可复核 JSON 和失败样本索引。
- 报告明确区分开发回归、合成评测、公开文本试点和正式独立评测。

## Phase 5 可观测、缓存和本地推理

### 可观测

沿 `FastAPI → PydanticAI → tool → Cypher/retrieval → rerank → Judge` 建立统一 trace。Temporal Workflow 和 Activity 使用同一 `trace_id` 关联，但不把原始问题、摘要、密钥和完整提示词上传。Langfuse SDK 基于 OpenTelemetry，可使用显式观察上下文和 `flush` 验证短进程导出。[Langfuse PydanticAI 集成](https://langfuse.com/integrations/frameworks/pydantic-ai)

### 版本缓存

新增 `app/versioned_cache.py`。图查询和文本查询的键包含 `core_release_id`、`evidence_release_id`、`identity_release_id`、`profile_release_id`、`text_release_id`、工具名和规范化参数哈希。查询向量键包含模型 revision 和规范化问题哈希。先实现进程内 LRU，再评估 Redis。发布指针切换后通过版本键自然失效。

### ONNX 基准

先固定当前已经验证的 MiniLM 量化重排模型作为 CPU 基线，再评估 embedding 模型。每次对比固定硬件、批大小、候选数、模型 revision 和题集，记录质量、P95、内存、启动时间和外部成本。量化收益不足时保留实验结果，不强行替换默认路径。

### 验收

- Langfuse UI 或 OTLP 接收端能看到脱敏 trace，短进程调用显式 flush 后仍可回收 span。
- 缓存命中不能跨发布版本，缓存命中和未命中结果集合一致。
- ONNX 报告能说明精度、延迟、内存和成本取舍。

## 时间与依赖门槛

按单人每天 4–6 小时估算，Phase 0–2 约 8–12 个有效开发日，Phase 3–4 约 8–13 个有效开发日，Phase 5 约 3–4 个有效开发日。真实语料许可、外部模型额度、Temporal 服务和 Docker 可用性会改变日历时间。

- Phase 1 通过后才迁移 Temporal。
- Phase 2 通过故障注入后才进入真实语料扩容。
- Phase 3 通过数据准入和检索消融后才冻结正式题集。
- Phase 4 通过独立评测后才输出正式评测指标。
- Phase 5 只在前四阶段报告完整且有剩余时间时实施。本轮不做 Phrase 5 LoRA 蒸馏。

## 交付清单

- 依赖锁文件、配置说明和离线启动说明。
- PydanticAI Agent、Temporal Workflow、Activity、Signal、Worker 和 API 迁移代码。
- Temporal 重放、故障注入、审批竞态、取消和 SSE 断点测试。
- 真实文本 manifest、审核清单、五组消融报告和 PROFILE 对比报告。
- 100 题正式保留集协议、评分 JSON、失败样本索引和脱敏 trace 验收记录。
- 版本缓存和 ONNX 基准报告。
- README 与产品实施总表只引用已验收数字。

## 暂不纳入

Phrase 5 LoRA 蒸馏、RDKit 结构相似检索、多租户权限、集群高可用、任意 Cypher 或 SQL、原始书籍入库、自动临床建议和未经授权的全文外发都不属于本轮交付。
