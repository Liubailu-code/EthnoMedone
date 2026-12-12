# 公开文本检索实测

2026-12-08 在真实 Neo4j 图的本机隔离副本上进行。未向图谱快照发布文本，未调用生成模型或外部推理 API。

## 语料与验证口径

- 原始出处为 1911 年《大英百科全书》在 Wikisource 的四个公开历史条目：[Ginger](https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/Ginger)、[Fennel](https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/Fennel)、[Ginseng](https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/Ginseng)、[Olive](https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/Olive)。[馆藏项目](https://en.wikisource.org/wiki/Wikisource%3AWikiProject_1911_Encyclop%C3%A6dia_Britannica)列明该版文字的公版来源。
- 只整理植物形态和历史记载，发布 8 条改写笔记；每条保留来源 URL、条目内位置、内容哈希和由拉丁种名核对的实体 ID。笔记不是原文抄录，也不是现代药理或临床资料。
- 固定 12 道英文开发题，每题指定一条支持切片，其余默认不相关；不是独立人工盲评或代表性采样。四组共用同一文本和查询，用本机 CPU 运行 [MiniLM ONNX](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2)，固定仓库版本 `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` 及模型、分词器 SHA-256，生成 384 维向量。实体约束组直接取出题时确认的实体，不能据此宣称系统自动识别了实体。

## 结果与失败样本

| 方法 | 命中@1 | 命中@3 | nDCG@3 |
|---|---:|---:|---:|
| CJK 全文索引的词法检索 | 9/12 | 9/12（75.0%） | 0.750 |
| MiniLM 向量检索 | 10/12 | 11/12（91.7%） | 0.875 |
| 词法和向量 RRF 融合 | 10/12 | 11/12（91.7%） | 0.875 |
| RRF + 预先确认的实体约束 | 12/12 | 12/12（100%） | 1.000 |

向量与混合均比词法多命中 2 题，Hit@3 增加 16.7 个百分点；本轮 RRF 未超过纯向量。词法漏掉了使用改写词汇询问姜花序、茴香开花和人参根形态的题。向量及混合补回后两题，仍未把没有明确物种名的姜花序问法排进前 3。提供正确实体后才补回该题；由于每个物种仅有两条笔记，实体约束组的 100% 不可外推到真实自动识别场景。

四组的 114 次引用返回全部通过项目证据接口回读，指标是**引用可回查**，不是“引用都能支持答案”。未测长文、中文检索效果、远程推理或答案正确率。

## 复现

用与主库不同的本机回环端口启动 **无活动文本版本的真实图隔离副本**。预先从固定模型仓库版本下载 `tokenizer.json` 与 `onnx/model.onnx`；脚本核验实际下载文件。依赖为 `onnxruntime` 和 `tokenizers`（带 NumPy）。

```powershell
python scripts/verify_public_text.py runtime/public-text-validation --model runtime/minilm-validation-1110a243 --disposable-copy
```

本次结果位于 `runtime/real-public-text-f3545df8/verification/report.json`，图谱快照保持未修改。

## 扩展对照与优化

增加公开条目 [Garlic](https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/Garlic)、[Coriander](https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/Coriander) 和 [Flax](https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/Flax)。扩展至 7 个条目、14 条非临床改写笔记、24 道英文开发题。模型及命中判定不变。四组原设置加一组扩大向量候选窗口的 RRF，共 318 条次引用回读一致。

| 方法 | 命中@1 | 命中@3 | nDCG@3 |
|---|---:|---:|---:|
| 词法 | 19/24 | 21/24（87.5%） | 0.833 |
| MiniLM 向量 | 22/24 | 22/24（91.7%） | 0.917 |
| 默认 RRF | 19/24 | 22/24（91.7%） | 0.871 |
| RRF，向量窗口从 12 放宽到 32 | 19/24 | 22/24（91.7%） | 0.871 |
| RRF + 预先确认的实体 | 23/24 | 24/24（100%） | 0.985 |

[RRF 原论文](https://doi.org/10.1145/1571941.1572114)是方法依据；[Elasticsearch 官方参考](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/reciprocal-rank-fusion)展示了候选窗口和最终输出数量分离的做法。本次扩大候选窗没有提升，默认不改。纯向量与 RRF 的 Hit@3 一样，但首位多命中 3 题，说明融合在这批数据上会影响顺序。新增 12 题各方法都命中首位，只增加覆盖，不提供排序增益证据。姜花序与茴香花形题仍是无实体条件下共同漏检点；预先提供正确实体不等于系统已自动消歧。后续优先补同形态、同属异种和无明确实体名的对照题，不继续用容易题扩大样本数。

**已落地的优化**：小范围精确向量路径原先返回逐条嵌入哈希给 Python，再发起第二次 Cypher 排序；现在用同一固定查询校验切片对应的内容哈希和向量维度，再做余弦排序，只返回有效计数和候选 ID，计数不完整即拒绝返回。ANN 路径及默认 RRF 未改。

在隔离副本上对 24 道混合检索开发题，每题每侧预热 2 次、采样 8 次，交错 A/B 顺序。前后共 384 次计时调用，候选顺序、返回结果与引用一致。含检索事务和引用组装的本机 P50 从 **12.53 降至 10.36 ms（-17.4%）**，P95 从 **17.91 降至 14.58 ms（-18.6%）**；不含生成向量耗时、HTTP 或外部模型。这是 14 条切片上的延迟观察，不代表生产并发或 ANN 路径性能。

扩展结果：`runtime/real-public-text-f3545df8/extended/report.json`。复现时加 `--extended`；复用含首轮发布的隔离副本时，再传 `--expected-current text-c7deb97afe6e1d6915d35f0268c98905`。
