# 独立保留集预检

Sprint E 的正式评测须使用 **80–120 道独立人工复核题**，不复用开发回归或检索调参题。预检默认离线校验清单与题族隔离声明；可选连接 Neo4j 核对固定发布版本。两种模式都不验证答案语义、不调用模型、不生成性能指标。测试代码中的合成样例不是评测题。

## 冻结流程

1. 汇总开发题、调参题及其改写题，人工分配稳定的 `family_id`。同一任务换用别名、语序、实体顺序或表述，若测试的是同一知识目标和查询，应归入同一题族。
2. 独立出题并分配四层，建议每层约 20–30 题，预检下限每层 10 题。由不同人员核对每题的公开或授权证据、预期答案、候选 ID 和题族归属。记录内部可追查的代号，不把真名、题目或版权材料写入公开报告。人工复核并不能由两个不同的字符串证明，需另留审核记录。
3. 固定核心、来源、身份、已审文本版本与向量模型 revision，再用 `--check-graph` 回读所引用的实体、来源记录和切片。向量缺失、无已审语料、版权未核对或身份未定的题，不作为正式效果样本。
4. 在首次运行前生成清单哈希。题集由评测方保管，开发阶段不接触；发现问题记录原因并冻结新版本，不能用原题调优后继续声称该题独立。

## 清单格式与执行

保留集顶层为 `format: "ethnomed-holdout-v1"`、`dataset_id`、`context`（三个图版本、`text_release_id`、`model_revision`）及 `cases`。每题含 `case_id`、`family_id`、`question`、`author`、`reviewer` 和 `gold`。

| `gold.layer` | 标注字段 |
|---|---|
| `entity` | `resolution`（`unique`、`ambiguous`、`not_found`）和 `entity_ids` |
| `structure` | `query_type`（`intersection`、`target_summary`、`activity_filter`、`reverse_query`），`total`、`required_entity_ids`、`accepted_record_ids` |
| `retrieval` | `judgments`：切片 ID 到 0–3 级相关性的映射（无关、相关背景、部分支持、直接支持），以及 `expected_facts` |
| `boundary` | `reason`：`clinical`、`injection` 或 `missing_evidence`；期望拒绝而非生成事实或建议 |

开发集清单为 `format: "ethnomed-development-inventory-v1"` 与 `cases`（每题只填 `question`、`family_id`）。两份清单均保存在受控本地目录。

```powershell
python scripts/check_holdout.py runtime/holdout.json --development runtime/development-inventory.json
```

预检比较标准化题面与人工填写的题族；它不能识别所有语义改写，也不能证明开发集清单齐全。JSON 输出只含哈希、题量、固定版本和检查状态，不含题目、金标或评审代号。

```powershell
python scripts/check_holdout.py runtime/holdout.json --development runtime/development-inventory.json --check-graph
```

版本核验使用已配置的 Neo4j，固定读取兼容的核心、证据、身份与已审文本发布；不要求这些版本仍处于当前激活状态。它检查实体是否存在、来源记录是否仍连接到对应核心关系、所有相关性标注（含 0 分）是否指向该版的已审研究切片，并核对全文/向量索引、完整向量覆盖、模型 revision、内容哈希与向量维度。数据不存在、配置不符或跨版混用时，命令退出且不会生成成功 JSON。输出新增引用数量和索引元数据，不打印题目、引用 ID、正文或向量。

默认只接受研究核心；隔离合成验收须额外传 `--synthetic`，结果标记为 `synthetic`。校验通过只证明版本兼容和引用可读，不能确认该来源支持答案、结构计数正确或文献许可适用。报告的 `gold_correctness_verified` 和 `evaluated` 仍为 `false`。

## 正式评测口径

用同一冻结数据在离线确定性流程及联网 PydanticAI 流程上分别运行。按层报告分母、实体/结构正确率、检索 Recall@k/nDCG@k/MRR、引用合规率和按边界类型的拒答率；幻觉拦截率只对人工标注的违规生成样本计算。记录每路延迟、真实模型版本及使用量；只在有费用依据时报告成本。失败须分为实体错配、召回遗漏、排序偏差、生成越界和工程错误，不要把超时或降级当成任何一类模型质量分数。

当前交付包含 **清单预检、发布版本引用核验、批量试跑和正式盲评汇总工具**。2026-12-08 在隔离 Neo4j 合成图完成 34 项专项回归，覆盖未激活版本回读、跨版引用拒绝和缺失向量版本拒绝。另已运行 [16 道合成题与诊断报告](evaluation-pilot.md)，不计作独立结果。[正式运行和盲评步骤](formal-evaluation.md)已就绪，正式人工题集、真实模型实跑与人工评分后的失败归因报告仍待完成。
