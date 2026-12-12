# 只读 MCP 连接与验收

```powershell
python -m pip install -e '.[mcp]'
python -m app.mcp_server
```

本机客户端把模块作为 `stdio` 子进程启动。启动目录为项目根目录；进程继承已配置的 Neo4j 连接变量。不要将密码写进共享配置。服务不启动 HTTP 监听或开放写操作。Streamable HTTP 未启用；只有服务工厂预留了授权回调，不是可部署的认证系统。

客户端先读取 `ethnomedone://releases/current`，再把结果的 `read_context` 原样带给后续调用。资源显示核心图、来源证据、身份解析版本、当前文本发布版本和数据边界。文本查询还应传入 `text_release_id`。不显式固定版本时，每次调用独立解析当前发布；翻阅带游标的来源记录需传入固定的 `read_context`。

Neo4j 最多提供 14 个只读工具，覆盖实体解析、档案、两药和多药求交、靶点聚合、正反查、关系证据和来源记录回读。SQLite 仅在显式指定历史基线时提供其支持的子集。文本检索默认隐藏，只有同时启用 `ETHNOMED_TEXT_RETRIEVAL=1` 和 `ETHNOMED_AGENT_TEXT_SHARING=1` 后才暴露。词法检索无需向量；混合检索需由客户端提供匹配索引的 `model_revision` 和 `query_vector`。服务端不会调用外部 Embedding 或 Rerank；客户端是否将结果转交模型由客户端自己控制。

## 验收

2026-12-08，使用 MCP Python SDK 1.30.0 和隔离 Neo4j 合成图，以下专项 7 项通过：

```powershell
$env:ETHNOMED_GRAPH_TESTS = '1'
python -m pytest -q -s tests/test_mcp_stdio.py
```

测试需要可写的**隔离**合成库来发布两版夹具；不要连接研究主图。测试会启动真实 MCP 服务子进程，校验工具发现、版本资源、查询、来源回读和混合检索。切换当前版本后，显式传旧版上下文仍能读到旧版结果；未知工具、文本未授权和跨版本参数不会被放行。`scripts/verify_mcp_stdio.py` 可单独探测已加载这组夹具的实例，输出 JSON，不写数据库。

这是协议与合成数据的功能验收，不是独立问答或真实语料效果评测。
