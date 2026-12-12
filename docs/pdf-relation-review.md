# PDF 关系候选审核

本地管理脚本 `scripts/review_pdf_relations.py` 使用 PostgreSQL 审计库。CLI 和 `/relation-review.html` 共用 PostgreSQL 审核账本。审核只改变候选和审核记录，图发布由发布脚本执行。运行环境需安装项目的 `postgres` 扩展，并配置 `ETHNOMED_AUDIT_DATABASE_URL`；未配置时命令拒绝运行，不会回退至 SQLite。

## 提交候选

先用 [PDF 暂存脚本](pdf-staging.md) 生成已校验的暂存包。管理员按原文准备 JSON 清单，当前只允许 `Herb -[CONTAINS]-> Compound`，每批最多 100 条。以下值为格式示例，提交时使用真实暂存包的标识、哈希及逐字摘录：

```json
{
  "bundle_id": "corpus:00000000000000000000000000000000",
  "core_release_id": "core-000000000000000000000000",
  "candidates": [
    {
      "chunk_id": "chunk:00000000000000000000000000000000",
      "content_hash": "0000000000000000000000000000000000000000000000000000000000000000",
      "subject_id": "H0000001",
      "predicate": "CONTAINS",
      "object_id": "C0000001",
      "quote": "Specimen alpha contained compound beta."
    }
  ]
}
```

只能提交 `chunks.jsonl` 中的研究切片。系统校验整个包和切片哈希，验证摘录在切片中原样出现，并从 PDF 来源键推导命名空间。审计库仅保存页码/项次、切片与摘录哈希、摘录在切片中的字符区间及候选元数据，不保存全文或逐字摘录。引用出现在原文不代表它支持关系；审核人须核对完整上下文、来源许可、否定或转述以及实体归属，不可按名称共现接受。本阶段仅校验实体 ID 类型和核心版本格式，实体在指定版本中是否存在仍需人工核对，发布前也必须复核。

## 审核操作

在 `/sources.html` 进入「PDF 关系审核」，输入来源命名空间即可分页查看队列。选择候选后，按页面定位回到原 PDF 核对，并以当前候选哈希和修订提交决定。远程部署使用操作令牌，审计记录绑定配置的审核人。

```powershell
python scripts/review_pdf_relations.py submit <PDF暂存目录ID> .\candidates.json
python scripts/review_pdf_relations.py list local-study --status pending --limit 25
python scripts/review_pdf_relations.py inspect local-study <候选ID>
python scripts/review_pdf_relations.py decide local-study <候选ID> accept --candidate-sha256 <候选哈希> --revision 0 --reviewer reviewer-01 --reason '原文和实体归属已复核'
```

列表可按状态筛选，下一页使用返回的 `next_after` 作为 `--after`。严格按来源命名空间查询：同一结构关系来自不同来源时，候选、状态及事件各自独立。这是业务隔离，不是用户权限系统；CLI 只供信任的本机管理员使用，审核人字段记录操作员填写的标识。理由不要包含临床内容、密钥或不必要的个人数据。

重复提交相同候选返回 `reused: true`，不会重开已裁决记录。修改同一候选的证据会被拒绝。待审候选只能 `accept` 或 `reject`；已接受候选可用最新修订号 `withdraw`。状态与事件同事务提交，过期修订或哈希不匹配的命令会被拒绝，需重新查看后再决定。事件记录审核人、理由、候选与证据内容哈希、核心版本和修订号。

## 验收范围

隔离 PostgreSQL 17 上已验证命名空间隔离、去重、拒绝受限切片、接受/拒绝/撤回、并发裁决及失败回滚。审核仍只影响待发布候选。[合成 PDF 两版发布验收](synthetic-pdf-relation-release.md) 另在隔离 Neo4j 上验证了撤回后的结构边和历史引用。真实 OA 文章审核、自动候选抽取和生产图增量发布待验收。
