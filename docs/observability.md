# Sprint C：可观测性与研究审计

## 本地默认行为

`ETHNOMED_TELEMETRY_ENABLED` 默认为 `0`，不初始化 SDK 或 Exporter，不依赖 Langfuse。`POST /api/research` 的每次已受理执行在现有 SQLite/PostgreSQL `AuditStore` 中保存 `interactive_research` 脱敏概要：运行 ID、状态、模式、版本上下文、降级标记、护栏代码、工具名/耗时/引用数量和已收到的模型用量。不记录问题、工具参数、答案、语料摘录、向量或密钥；`/api/research` 的离线模式也不再生成旧版完整运行副本。`/api/ask` 同样记录脱敏概要。为支持 `/api/runs` 回读，本地完整回读文件保存最多 256 条、7 天。正常退出时 API 和独立 Worker 刷新并关闭 OTLP exporter。报告审计库仍须保存审批材料以支持续跑，不能把它当作脱敏追踪库。

`model_calls` 是 Agent 交给适配器的调用次数，不是 HTTP 重试次数。Token 数来自收到的用量字段；设置 `LLM_INPUT_COST_PER_1K` 或 `LLM_OUTPUT_COST_PER_1K` 后才有估算金额，且不含失败请求可能产生的费用或基础设施成本。

## 可选导出

1. 安装 `python -m pip install '.[observability]'`。在 API 和独立 Worker 的进程环境中同时配置 `ETHNOMED_TELEMETRY_ENABLED=1` 和 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`。端点使用 HTTPS；允许本机回环 HTTP 供本地部署或测试使用。未给出有效端点时不导出。
2. Langfuse 可使用 `<host>/api/public/otel/v1/traces`。从项目设置取用于 Basic 认证的 Public Key / Secret Key，在本机进程环境配置 `OTEL_EXPORTER_OTLP_TRACES_HEADERS`，包含 `Authorization=Basic <编码凭据>` 和 `x-langfuse-ingestion-version=4`，不要把值写入 Git。参考 [Langfuse OTLP 接入](https://langfuse.com/integrations/native/opentelemetry) 和 [OpenTelemetry Python Exporters](https://opentelemetry.io/docs/languages/python/exporters/)。
3. 用一个合成问答和一个合成报告验证。问答与报告各阶段按 `langfuse.session.id` 和 `langfuse.trace.metadata.run_id` 过滤。同一进程内的操作可以形成子 span；不同 HTTP 请求、审批与 Worker 调度可以形成不同 Trace，同一报告以 `run_id` 聚合，而不是假设跨进程都在一条活动 Trace 内。

Exporter 使用独立的 TracerProvider 和有界批量队列，不收集其他自动埋点。仅发送白名单字段，例如运行 ID、阶段、工具名称、耗时、状态、引用数和模型用量。异常只标记 span 状态，不采集异常消息或堆栈。远端故障不切换数据后端，也不使业务依赖遥测送达；审计持久化与 OTLP 是不同的路径。

## 验证边界

`tests/test_observability.py` 使用真实 SDK 和本机 HTTP 接收端解码 OTLP Protobuf，检查父子 span、会话 ID、用量、费用和脱敏。`tests/test_audit.py` 检查拒答概要能在两套审计后端回读，`tests/test_research_agent_graph.py` 检查多步工具及聚合用量。Docker Compose/Langfuse UI 和完整故障矩阵仍需单独验收。

## 联网护栏与原文核验

联网问答在访问图谱或调用模型前，以本地规则复查规范化后的输入，包括部分个人诊疗措辞、间接指令、全角字符和不可见格式控制符。联网报告也使用这套输入规则。联网问答对进入模型的已审核摘录单独筛查，拒绝的片段不会进入模型载荷或引用白名单；固定图查询和默认离线问答不受此改动影响。

在 API 进程设置 `ETHNOMED_EXTRACTIVE_CHECK=1` 后，每条联网问答陈述都必须等于其所引记录的完整文本，只做 Unicode NFC 与空白规范化。不完整的已审核摘录不会发给模型；改写、反转否定或加不支持的引用会拒绝整份输出，`auto` 不因此切换离线。模型辅助原文摘编的报告始终独立复核原文。

这些确定性规则不证明语义蕴含、实体绑定或临床效力，也不保证覆盖所有间接注入。

## 独立证据 Judge

默认关闭。配置 `ETHNOMED_EVIDENCE_JUDGE=1`、`EVIDENCE_JUDGE_BASE_URL`、`EVIDENCE_JUDGE_MODEL` 和 `EVIDENCE_JUDGE_API_KEY` 后，`/api/research` 的 `llm` 和 `auto` 模式对通过规则校验的答案再做一次独立模型核验。地址须为 HTTPS（本地测试可用回环 HTTP）；模型名须与生成模型不同。只在该供应商已获准接收陈述和引用原文时启用。它不扩大 `ETHNOMED_AGENT_TEXT_SHARING` 的文本访问范围，也不适用于离线、旧版 `/api/ask` 或报告审批。

单次最多核验 6 条陈述、每条最多 3 条引用，每个文本字段不超过 640 字符。只提交陈述与生成模型实际看到的完整引用文本。不包含原问题字段、来源标识、工具参数或历史消息。截断或未外发的原文不能被补送；超出预算则拒答，不拆分或截取证据。只有所有标签均为 `supported` 才能发布答案；`unsupported`、`uncertain`、无可核验引用、超时及无效响应均拒答，`auto` 不回退。审计仅保存状态、判定枚举和汇总用量，不保存发送内容；费用仍只统计已配置费率的调用。

目前使用模拟 Judge 响应验收契约与拒答路径，并未测量真实模型的蕴含准确率。报告继续使用原文核验；若未来扩展为模型 Judge，须在报告审批中显式授权额外的数据接收方。独立输入语义分类器与实体绑定仍未实现。
