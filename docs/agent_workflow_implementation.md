# Agent 与 Workflow 实施记录

本文件对应 `implementation_plan.md` 的 Agent/Flow 主线，记录当前可复现的代码边界。数据快照、原始书籍、缓存、运行记录和报告输出均由 `.gitignore` 排除，仓库只保留流程代码与脱敏测试。

## 已实现

- `app/model_adapter.py`：OpenAI-compatible Chat/Embedding/Rerank 统一适配器；并发、超时、指数退避、429/5xx 熔断、Token/费用预算；失败不会静默切换，离线结果必须显式标记 `degraded`。
- `app/guards.py`：临床/注入输入拦截，固定工具输出的引用存在性、数值/比较符号和合规核验；外部文献只能作为有界 JSON 数据块进入提示词。
- `app/interactive_agent.py`：受控多轮 Agent，复用 `tools.py` 白名单和固定 `ReadContext`；支持 `offline`、`llm`、显式降级的 `auto` 三种模式。
- `app/workflows.py`：`ResearchReportWorkflow` 的歧义确认、并行固定工具调用、范围审批、报告终审、内容哈希和幂等 `operation_key`；`IngestionWorkflow` 的 JSON/Markdown 语义/标题切片、失败隔离和审核队列。
- `app/audit.py`：本地离线可用的审计/Checkpoint/SSE 事件回放接口。部署到 PostgreSQL 时保留同一状态契约，不把原文或密钥写入审计记录。
- `app/mcp_server.py`：只读 MCP facade；可选安装 FastMCP 后以 `stdio` 暴露同一工具注册表，不接受任意 Cypher/SQL。
- `compose.dev.yaml`、`scripts/dev_stack.ps1`：PostgreSQL 默认服务，Langfuse/Neo4j 使用 `full` profile；不挂载研究数据目录。
- `scripts/chunk_corpus.py`、`scripts/fetch_publications.py`：显式调用才会写入被忽略的 staging 目录，不自动导入 Neo4j。

## 验收边界

`python -m pytest -q` 覆盖原有图/服务回归和 Agent/Workflow 离线契约。当前环境没有 Docker、LangGraph、FastMCP 或 PostgreSQL 驱动，因此 Compose、LangGraph/Postgres Checkpointer、Langfuse UI 和真实外部模型调用需要在具备相应依赖的环境中再做集成验收；离线确定性流程不会隐式回退数据后端。
