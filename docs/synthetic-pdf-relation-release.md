# 合成 PDF 两版发布验收

这个验收只使用合成数据，不读取真实数据源，不连接项目主图，也不发布真实 PDF 内容。发布对象仅为 `Herb -[CONTAINS]-> Compound`。

## 复现

准备两个新建的本机临时实例：空 Neo4j 5.26 数据库与专用 PostgreSQL 审计库，分别绑定回环地址和独立端口。安装项目的 `postgres`、`ingest` 可选依赖及验收用的 `reportlab`。在启动脚本的同一 PowerShell 会话中设置：

- `ETHNOMED_RELATION_DEMO_NEO4J_URI`，如 `bolt://127.0.0.1:19729`。
- `ETHNOMED_RELATION_DEMO_NEO4J_PASSWORD`，临时库凭据。
- `ETHNOMED_RELATION_DEMO_POSTGRES_URL`，专用库连接地址（不要写入源码或报告）。

```powershell
python scripts/verify_pdf_relation_release.py runtime/synthetic-pdf-release-run
```

脚本拒绝远程地址、常用生产端口、项目主图端口和非空 Neo4j 图。每次复现需要新的输出目录和干净的临时数据库。进度写到 stderr；成功时 stdout 和输出目录中的 `report.json` 都包含结构化结果。运行结束后关闭两个临时实例。

## 验收结果

2026-12-08 使用 Docling 2.156.0、PostgreSQL 17 和 Neo4j Community 5.26.34 实跑以下场景：

| 验收 | 观察结果 |
|---|---|
| 重复导入 | 两个 PDF 各自复用原暂存包和候选。相同图版本再次导入，核心、证据和身份层的数量、属性指纹与链接校验未变。 |
| 损坏文件隔离 | 真实 Docling 解析拒绝损坏文件；暂存目录、已接受候选和当时的发布版本均未变化。 |
| 双来源撤回 | A、B 共支持的边从“两条证据、一个边”变为“仅 B 的证据、一个边”，B 的证据 ID 不变。 |
| 唯一来源撤回 | 仅 A 支持的边在新版消失，按旧版核心和证据版本仍能读取该边及 A 的原证据记录。 |

PostgreSQL 用单条查询固定当前已接受、且有匹配审核事件的候选集合。每版都从同一个合成基线独立构建，`projection.json` 记录基线版本和候选哈希；其指纹确定投影核心版本。不改变基线已有支持，也不删除发布历史。两版各自审计核心、证据和身份索引后，才显式切换当前读取版本。PostgreSQL 的撤回状态在下一次构建时生效，不会直接改图。

这是合成验收，不是生产增量导入工具。真实开放获取文章、真实来源许可、面向审核员的页面和实体消歧仍未验收。
