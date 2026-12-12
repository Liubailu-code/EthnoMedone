# Temporal 报告 Worker 故障恢复

本地验收使用 Temporal Python SDK 1.38.0、Temporal Development Server 1.32.3、PostgreSQL 17 和合成图数据。测试没有调用外部模型或真实研究数据。

| 故障点 | 恢复行为 |
| --- | --- |
| Activity 已提交材料，Worker 在返回结果前退出 | Temporal 重试 Activity，operation_key 读回已提交位置，工具审计和状态事件不重复 |
| 同一审批节点收到并发提交 | Workflow Update 以版本和内容哈希校验，只有一个提交成功，另一个返回 409 |
| Activity 执行期间取消 | Workflow 设置取消标记，已发出的外部调用允许完成，后续阶段不会越过 cancelled |
| Worker 进程重新启动 | Event History 重放小型状态，Activity 只从审计账本继续，SSE 通过事件序号补读 |

Activity 的幂等键由 run_id、阶段、输入哈希和固定 read_context 哈希组成。PostgreSQL report_operations 账本保存 workflow_id、Temporal run_id、版本、读取上下文和结果摘要。业务材料、审批和 SSE 事件仍由 AuditStore 保存，Temporal Workflow 只保存控制状态。

本机全仓回归含 PostgreSQL 和 Temporal 集成用例。端口绑定受限时，OTLP 回环测试按环境条件跳过。完整 Compose 与远程 CI 待实跑。

启动本地服务可以使用 Temporal CLI 或 Compose。官方 CLI 的开发服务命令如下。

```bash
temporal server start-dev
```

也可以启用 compose.dev.yaml 的 temporal profile，再为 API 和 Worker 注入 ETHNOMED_TEMPORAL_ADDRESS、ETHNOMED_TEMPORAL_TASK_QUEUE、ETHNOMED_AUDIT_DATABASE_URL 和 ETHNOMED_REPORT_ENGINE=temporal。

```bash
python scripts/run_report_worker.py --workers 4
```
