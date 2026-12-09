# 报告 Worker 故障恢复

2026-12-08 在独立本机 PostgreSQL 17 上验收。Worker 使用真实的 LangGraph PostgreSQL Checkpointer 和独立进程；工具读取使用明确启用的合成 SQLite 快照。没有外部模型调用，也不涉及线上或真实研究数据。

| 故障点 | 终止前可见状态 | 新进程恢复结果 |
|---|---|---|
| 工具已执行，范围材料和事件已写入事务但未提交 | `gathering`，0 条可见工具审计 | 未提交事务回滚；新进程重做查询，提交一份范围材料和 6 条工具审计 |
| 范围审批已提交，草稿及其事件尚未提交 | `approved_scope`，审批有效，草稿不可见 | 从持久审批重做草稿，等待终审，不重复审批 |
| 终稿已提交，LangGraph 节点尚未返回以保存执行位置 | `completed`，终稿哈希与终审一致 | 终态以审计库为准，Worker 重启后不再领取该任务，不产生重复终稿或事件 |

验收通过子进程的同步信号定位故障点，再强制终止测试 Worker，不靠固定延迟猜测时机。恢复后检查 7 条连续事件、2 条与各自哈希一致的审批记录、6 条工具审计及未改变的终稿。**零重复提交不等于工具调用恰好一次**：未提交的只读查询可重跑。测试不覆盖外部模型副作用、数据库本身崩溃或 Compose 部署。

Worker 通过 PostgreSQL 连接池和会话级按报告 advisory lock 互斥。外部 RPC 执行期间不保持审计事务，锁连接在提交完成后显式释放。图谱、检索和瞬态模型错误按任务列的 `attempt_count` 与 `next_retry_at` 退避，超过上限后记录 `retry_exhausted` 并进入失败态。

对隔离的测试数据库设置 `ETHNOMED_TEST_POSTGRES_URL` 后执行：

```powershell
python -m pytest -q tests/test_audit.py -k process_death
```

本轮定向用例 1 通过、1 跳过（Worker 不支持以 SQLite 作为审计库）；同一隔离 PostgreSQL 下全仓回归 192 通过、16 跳过（未启用 Neo4j 集成测试）。JUnit 记录位于 `runtime/sprint-c-worker-fault-c46d8785/`。
