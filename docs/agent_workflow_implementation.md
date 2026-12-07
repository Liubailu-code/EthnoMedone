# Agent 与 Workflow 实施记录

本文件对应 `implementation_plan.md` 的 Agent/Flow 主线，记录当前可复现的代码边界。数据快照、原始书籍、缓存、运行记录和报告输出均由 `.gitignore` 排除，仓库只保留流程代码与脱敏测试。

## 已实现

- `app/model_adapter.py`：OpenAI-compatible Chat/Embedding/Rerank 统一适配器；并发、超时、指数退避、429/5xx 熔断、Token/费用预算；失败不会静默切换，离线结果必须显式标记 `degraded`。
- `app/guards.py`：临床/注入输入拦截，固定工具输出的引用存在性、数值/比较符号和合规核验；外部文献只能作为有界 JSON 数据块进入提示词。
- `app/interactive_agent.py`：受控多轮 Agent，复用 `tools.py` 白名单和固定 `ReadContext`；支持 `offline`、`llm`、显式降级的 `auto` 三种模式。
- `app/workflows.py`：`ResearchReportWorkflow` 的歧义确认、固定工具调用、范围审批、报告终审、内容哈希和幂等 `operation_key`；`IngestionWorkflow` 的 JSON/Markdown 语义/标题切片、失败隔离和审核队列。
- `app/audit.py`：报告状态、审批、工具摘要与 SSE 回放支持显式配置 PostgreSQL；包含版本化迁移、并发幂等创建、按任务递增事件序号和状态/事件同事务写入。默认本地 SQLite 审计文件保持离线可用。报告状态可包含用户问题与证据片段，应用数据库应限制访问；原始语料文件和密钥不进入数据库迁移，入库切片留在本地 staging。
- `app/mcp_server.py`：只读 MCP facade；可选安装 FastMCP 后以 `stdio` 暴露同一工具注册表，不接受任意 Cypher/SQL。
- `compose.dev.yaml`、`scripts/dev_stack.ps1`：PostgreSQL 默认服务，`full` profile 提供固定版本的 Langfuse Web/Worker、ClickHouse、Redis、MinIO 与可选 Neo4j；应用审计库和 Langfuse 使用不同 PostgreSQL 数据库，不挂载研究数据目录。`dev_stack.ps1 -Action Up -Full` 先校验 Compose 插值，再使用 `--wait` 等待健康门禁。
- `scripts/chunk_corpus.py`：构建、校验仅存于本地的语料暂存包。嵌套 JSON 以明确字段映射提取并保留 JSON Pointer，Markdown 保留标题层级和含末节在内的准确行号。稳定 ID、计数、文件哈希和文档端点可对账；识别出的 `clinical_restricted` 与其余待审片段分文件存储。规则分区不是内容安全认证，所有输出仍为 `extracted_unverified`。HTTP 暂存默认关闭，显式开启后仅接收语料根下的相对路径且不返回原文。
- `scripts/fetch_publications.py`：用 PubMed ESearch 固定匹配总数和 PMID 清单，EFetch 按批取回结构化摘要、DOI、期刊、年份、MeSH 和版权声明；每批对账后保存断点，全部完成后才生成可切片的本地 JSON。无摘要记录单独计数，不生成空文档。按 [NCBI 数据使用要求](https://www.ncbi.nlm.nih.gov/home/about/policies/) 限速；产物保持未审核，授权状态未知，不自动发布或链接实体。本轮使用模拟 E-utilities 响应验证，没有启动真实大批量采集。
- [本地文本发布与索引](text-release.md)：审核清单绑定暂存包、片段哈希、使用依据和核心版本；读回对账后同事务更新 `TextState`。CJK 全文索引只覆盖审核通过的发布片段；余弦向量以片段哈希、发布版本及模型版本绑定，独立于不可变文本投影。
- Phase 2：`/api/retrieve` 显式启用后支持固定文本发布版的词法、向量及 RRF 混合检索。向量由调用方提供；小范围精确求余弦，大范围用 ANN 后过滤与覆盖告警。默认不发送语料，历史引用按固化文本版本回读。重排独立授权且需逐次请求，只发送有界的已审核摘录；异常不静默回退。
- `/api/retrieve` 的 `include_graph_context` 在最终排序后从命中文本的审核实体链接扩展一跳，按固定核心和证据版本对账。只返回可回读的来源台账记录，最多 12 条；不改变排名，不传给外部模型，不把数据库关联当作文本结论。
- `/api/research` 单独启用文本分享后，联网模式可调用 `search_evidence_hybrid`。工具固定本轮核心与文本发布版本和原始用户问题，使用调用方提供的向量，或明确走词法。只向已配置聊天服务发送有界的已审核摘录，不发送查询向量。默认禁用，离线和原问答入口不变。已用隔离 Neo4j 和模拟聊天服务验证运行中切版及引用回读，未调用真实模型或启用重排。
- `scripts/evaluate_retrieval.py`：固定人工标注与发布版本，对比词法、向量、纯 RRF 和带图约束 RRF；另有需授权的重排组。在隔离 Neo4j 上用合成标注和模拟重排验证了五组口径，不作为真实语料独立评估。
- 独立评估预检：`--check-only` 不调用模型，校验版本、索引、已审核片段和向量一致性；`--development-plan` 可检测规范化后的完全重复查询，正式报告附前 K 标注覆盖率。当前本地暂存只发现合成包，未发现真实发布审核包或独立标注集，未生成真实评估分数。
- Phase 1 结构工具：`resolve_entity`、`get_entity_profile`、`compare_many_herbs`、`summarize_herb_targets` 已接入 Neo4j 工具注册表，保持 SQLite 基线及原双药比较契约不变。共同成分要求每味药材分别满足精确来源筛选；靶点和来源统计按图中的成分—靶点关系去重，不计实验次数。数值筛选要求指定活性类型，只接受带 `=` 且有正值 `standard_value_nM` 的记录，不把 `<`、`>` 或缺失值当精确值。两项聚合结果使用可回读的版本化查询凭据，不冒充来源台账记录。
- Phase 3 报告持久化：首次查图前保存核心、证据和解析版本，澄清及进程重开后继续按旧版本读取；已审批材料的生成与归档不再重新查图。范围审批绑定问题、候选与证据，终审绑定报告草稿；两处都绑定完整读取版本。每条陈述只引用该实体查询返回的证据。审批调用必须提供当前内容哈希；相同检查点上的竞争决定只允许一次提交，审批、工具摘要、状态与事件按相应节点同事务写入。旧检查点仅供读取，用新的 `operation_key` 重新开始。
- Phase 3 独立报告 Worker：`ETHNOMED_REPORT_ENGINE=langgraph` 仅影响新建报告；API 写入任务、澄清和双审批，`scripts/run_report_worker.py` 独立轮询并推进。LangGraph `PostgresSaver` 保存运行 ID 和执行位置；材料、审批和事件以审计表为准。按报告加 PostgreSQL advisory lock，分别等待澄清、范围审批和终审。事件接口支持 `Last-Event-ID` 或 `after` 断点补读，不是持续推流。
- Phase 3 报告页面：`/reports.html` 管理新建、消歧、按运行编号恢复和终审后 JSON 导出；`/report-review.html` 查看指定轮次的版本与证据，并按对应哈希通过或驳回。浏览器用隔离合成图验证桌面和窄屏布局、两轮审批、过期审批拒绝、引用回读与导出。页面未增加全局报告列表或身份认证，仅供可信本地环境使用。
- Phase 3 已审核文本：默认仅图谱；启用 `ETHNOMED_TEXT_RETRIEVAL` 后，新建报告可显式选择文本。首次采集前固定兼容文本发布，消歧后按确认的药材 ID 检索人工链接的片段，最多 4 条。摘录与图谱陈述分开，两轮审批绑定摘录文本与版本；终审后的 JSON 保留可回读引用。没有合适发布时维持待执行，无命中时明确留空，不扩大检索范围。此路径为图谱加本地关键词检索，不调用模型、向量或重排。
- Phase 3 探索问答：`/api/research` 联网模式使用 LangGraph 的模型、固定工具、引用核验节点，保留轮次、工具调用次数和节点间时间预算。实体解析不唯一时结束本次请求；用户选择业务 ID 后按原图版本重新提交，不恢复模型会话。默认仍为确定性离线模式，`/api/ask` 保持兼容。`auto` 只在模型不可用时显式降级，不用离线回答替代不合格引用或预算拒绝。

## 验收边界

`python -m pytest -q` 覆盖原有图/服务回归和 Agent/Workflow 离线契约。设置 `ETHNOMED_TEST_POSTGRES_URL` 后，`python -m pytest -q tests/test_audit.py` 会在指定测试库中创建临时 schema，验证双后端事务回滚、并发事件编号、重新打开后的状态/审批回读和 API 回放。2026-12-06 在隔离 PostgreSQL 17 上运行全量测试：52 通过、3 跳过；GitHub Actions 另配置 PostgreSQL 16 测试。

默认仍使用确定性 runner；LangGraph 报告 Worker 必须显式启用，启用后不回退到 SQLite。启用 PostgreSQL 不会自动迁移本地历史，不影响 Neo4j 数据后端。报告向量排序、实时推流、取消和完整故障矩阵待做。当前工作区未安装 Docker Desktop，因此本机未宣称 Compose/Langfuse 实跑通过；安装 Docker 后使用 `scripts/dev_stack.ps1 -Action Up -Full` 完成联合健康验收。FastMCP 客户端和真实模型仍需独立联调。

2026-12-07 用隔离 PostgreSQL 17 和 Neo4j 5.26.34 合成图运行全量测试，验证并发审批、故障回滚、审计记录被改动时拒绝推进，以及发布切换后续跑和引用回读。未提交检查点的只读工具查询可能在重试时执行多次，但不会产生重复的已提交审计记录。

新增 Worker 用 LangGraph 1.2.25 和 PostgresSaver 3.2.1 在同一隔离环境验证：全量 123 通过、2 跳过（Worker 不使用 SQLite 审计）。覆盖同一报告的 Worker 互斥、审计提交后但编排尚未保存时的故障注入、独立 CLI 进程重开、双审批暂停和 SSE 游标补读。GitHub Actions 已配置安装 Worker 依赖，远程结果单独验收。

Phase 1 图聚合、文本发布、CJK 全文与余弦向量索引，以及 Phase 2 检索 API，均在隔离的本地 Neo4j 5.26.34 Community 合成数据上验证。已验证实体和版本隔离、精确与 ANN 分支、覆盖警告和引用回读。本地语料暂存已对 27 份 JSON 和 35 份 Markdown 做只读格式核对，未落盘真实语料片段。未修改真实图谱或原始语料。真实内容审核、自动实体链接建议、真实模型向量和检索消融仍待实施。
