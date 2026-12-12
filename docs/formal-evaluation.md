# 正式保留集运行与盲评

正式运行必须满足三个前提：独立出题/复核的冻结清单、同一版本内已授权的真实文本和向量、已批准使用的真实模型与预算。合成试跑、开发题和模拟 API 不计入正式结果。当前工作区还没有满足这三项的正式批次。

## 输入与运行

将文件保存在 Git 忽略的 `runtime/` 下。这里的文件名用于示例，不代表已有正式题目或授权：

| 文件 | 谁提供、如何核验 |
|---|---|
| `holdout.json` | 独立出题人与复核人按 [保留集协议](holdout-protocol.md) 冻结 80–120 题，含固定图、证据、身份、文本发布和 Embedding revision。另留真实来源与外发许可记录。 |
| `development-inventory.json` | 开发方登记所有已用于开发与调参的题面和题族，含真实试跑题。 |
| `holdout-vectors.json` | 在获准的环境中生成，格式为 `case_id` 到 `{model_revision, query_vector}` 的映射，覆盖正式集中每一道检索题。 |

先做版本与分割预检，再运行正式批次。只在确认证据可外发、设置本机模型和预算后加入 `--allow-external-sharing`。不要把密钥放进清单。

```powershell
python scripts/check_holdout.py runtime/holdout.json --development runtime/development-inventory.json --check-graph
python scripts/run_evaluation_pilot.py runtime/holdout.json runtime/formal-run --holdout --live --allow-external-sharing --development runtime/development-inventory.json --vectors runtime/holdout-vectors.json
```

正式运行写出 `report.json`（评测管理员保管）和打乱顺序的 `blind-review.json`（只给复核人）。盲评文件不含调用模式、工具轨迹、故障分组或模型名称。保留集及答卷仍属于私有评测材料，不可提交到 Git。没有与批次绑定的盲评文件、没有可用真实模型回答，均不能输出正式评分。

## 人工复核与评分

复核人不能是出题人。盲评文件只编辑顶层 `reviewer` 和各条 `mark`；工具会验证批次及题面、答案、金标、引用的指纹。引用根据同一冻结版本回读；尽量不要按行序猜测模式。

- `answer_correct`：实体、集合/计数、事实或拒答理由与金标一致。也要检查关键遗漏；工具查对不等于答案答对。
- `citation_verdict`：`supported` 表示引用支持该题所作陈述；答了结构/检索问题却无引用时标 `unsupported`。不需要引用的澄清、合法拒答等标 `not_applicable`。
- `primary_failure`：通过时填 `null`；失败只填有证据的首个阶段。可选 `entity_mismatch`、`retrieval_miss`、`ranking_error`、`generation_error`、`citation_mismatch`、`refusal_error`、`undetermined`。无法从盲答卷区分召回和排序时填 `undetermined`；独立检索探针不得冒充 Agent 实际工具调用。

```powershell
python scripts/score_holdout.py runtime/holdout.json runtime/formal-run/report.json runtime/formal-run/blind-review.json runtime/formal-score.json
```

评分按模式和层报告分子/分母、端到端通过率、人工可评答案正确率及引用支持率；边界另外按类型统计正确拒答。共同支持的三个层保留同题配对计数，离线问答不支持的文本层单列。工程失败计入端到端分母，不算正确拒答，也不进入可评答案分母。Recall@k、nDCG@k、MRR@k 来自独立探针；模型成本为有单价配置的估算。没有独立标注的拦截前生成样本，不报告幻觉拦截率；未经预先约定的推断设计，不将描述性差异称为显著。
