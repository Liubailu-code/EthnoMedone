# Sprint A 执行记录（2026-12-07）

## 已验证

| 项目 | 结果 | 边界 |
|---|---|---|
| 本地真实核心图 | Neo4j Community 5.26.34；核心 `core-774e8f248ccbb20b7e49e069`；别名 `identity-bf30cbf8f5a01e6e90cb4b44b233ddde` | 仅对真实图执行只读查询；未创建真实文本发布 |
| 藏药志 JSON | 210 个药材文档；1,242 条研究切片、1,597 条受限切片；912 条有实体候选，其中 334 条包含有歧义别名 | 规则分流和候选生成，不是人工审核 |
| 中国药典 2025 版第 1 部 Markdown | 1 个卷级文档；1,301 条研究切片、2,229 条受限切片；588 条有实体候选，其中 397 条包含有歧义别名 | 整卷本地暂存，尚待选取子集与人工审核 |
| 容量 | 2,100 个合成文档、切片和链接；全部索引成功；导入 2,100 个 512 维合成向量 | 默认限制保持 500，测试显式放宽到 3,000 |
| 失败恢复 | 注入最终对账失败后，当前指针不变、按待发布 ID 读取失败、全文索引命中为零；重试补齐发布，回放无重复 | 隔离 Neo4j，不能视为未审真实数据零泄露的证明 |
| `PROFILE` | 图约束范围查询返回 2,100 条；38,005 DB hits，服务端读取 86 ms；重试发布约 1.56 s，向量导入约 3.73 s | Neo4j 堆 256–512 MiB、页缓存 128 MiB；单次合成观测，不是延迟基准或召回率 |
| PostgreSQL 与 Worker | 独立 PostgreSQL 17 临时实例 + 隔离 Neo4j：139 通过、2 跳过（SQLite 参数组跳过仅支持 PostgreSQL 的 Worker 测试）；独立 `run_report_worker.py --once` 空队列轮询成功 | JUnit 落在 `runtime/sprint-a-pg17-4a09fca0/pytest.xml`；不代表 PostgreSQL 16 Compose 或远程 CI |

本地暂存包和实体候选文件在 `data/ingest-staging/`，前缀分别为 `sprint-a-tibetan-json-20261207`、`sprint-a-pharmacopoeia-part1-20261207`。核对依据为 `manifest.json` 和独立的 `*-links.json`。候选生成脚本验证清单与内容哈希，只读研究分区，不生成 `review.json`。不要用候选命中数估计链接精度或药效证据。

可在明确指向隔离实例的终端中，设置 `ETHNOMED_GRAPH_TESTS=1` 后复验：

```powershell
python -m pytest -q -s tests/test_text_release.py tests/test_text_indexes.py tests/test_hybrid_retrieval.py tests/test_corpus_linking.py
```

## 下一步验收

1. `scripts/dev_stack.ps1 -Action Up -Full` 实际返回缺少 Docker CLI。恢复 Docker Desktop 和 Compose v2 后，重跑 PostgreSQL 16、Langfuse 联合健康检查和实跑验收。
2. 在本地配置有效的 `NCBI_EMAIL` 后执行下方固定查询。ESearch 首轮选择 300 篇，目标为 200–500 篇可审核摘要。许可、实体链接和人工抽查通过后再扩大到 2,000–5,000 篇。目标实体来自已发布核心图中按关联成分数量排名靠前、具可辨识种名的药材（包括 `H0000996`、`H0002895`、`H0001003`、`H0002894`、`H0004346`、`H0004285`）。该排名仅是采样依据。不要把 PubMed 可见性当作再分发许可，参见 [NCBI E-utilities 使用规则](https://www.ncbi.nlm.nih.gov/books/NBK25497/#chapter2.Usage_Guidelines_and_Requiremen)。
3. 把选定来源作为一个新本地输入目录重新切片，并基于该**新包**生成候选、人工复核内容安全性、使用依据和实体归属。只有明确通过的切片才可写入该包的 `review.json`。最终正式发布前，用真实候选规模重新测量堆、索引和 `PROFILE`；外部 Embedding 仅处理明确准许外发的审核内容，且按模型修订与 `content_hash` 缓存。真实消融和发布报告仍是独立验收项。

```powershell
$query = '("Citrus sinensis"[Title/Abstract] OR "Panax japonicus"[Title/Abstract] OR "Citrus reticulata"[Title/Abstract] OR "Panax ginseng"[Title/Abstract] OR "Zingiber officinale"[Title/Abstract] OR "Vitis vinifera"[Title/Abstract]) AND (phytochem*[Title/Abstract] OR flavonoid*[Title/Abstract] OR constituent*[Title/Abstract] OR metabolom*[Title/Abstract]) AND hasabstract[text] AND ("1900/01/01"[Date - Publication] : "2026/12/07"[Date - Publication])'
python scripts/fetch_publications.py $query --retmax 300 --output data/ingest-staging/sprint-a-pubmed-20261207.json
```

## 2026-12-11 PubMed 试点

本轮查询在 PubMed 匹配 2,587 条记录，按相关性取前 300 条。300 条均有摘要。按固定 PMID 重读 EFetch XML，每条保留摘要哈希、采集时间、解析版本和撤回状态。源记录中 300 条均未标注撤回或关注声明。PubMed 的版权声明和公开可见性用于查证，发布依据须逐条复核。[NCBI 数据使用要求](https://www.ncbi.nlm.nih.gov/books/NBK25497/#chapter2.Usage_Guidelines_and_Requiremen)

本地暂存包有 371 条研究切片，另有 34 条切片由关键词规则划为受限。只读图谱候选为 284 条研究切片匹配了实体，其中 97 条至少有一个歧义别名。剩余 87 条无候选。候选固定核心、证据与身份解析发布版本。

暂存材料位于 `data/ingest-staging/`。`pubmed-pilot-audit-20261211-v2.json` 保存摘要、语料与候选清单哈希，并提供 30 个抽查定位，覆盖有候选、歧义和无候选三组。复核人员可按 PMID 核对使用依据、候选实体与安全分区后填写正式审核清单。当前试点处于待人工审核状态。
