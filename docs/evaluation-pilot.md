# 评测试跑与正式交接

2026-12-08 已在隔离 Neo4j 实跑四层各 4 道合成开发题，不调用外部模型。实体层 4 道的工具结果与夹具一致；边界层 4 道观察到预期拒答；结构层 2 道观察到对应工具、另 2 道未观察到专用聚合工具；4 道本地混合检索探针均找到夹具正例。不是问答准确率，不能外推到真实语料。

## 复现与输出

在**空白隔离 Neo4j** 的非默认回环端口设置 `NEO4J_URI` 等连接信息，然后运行：

```powershell
python scripts/prepare_evaluation_pilot.py runtime/synthetic-pilot
python scripts/run_evaluation_pilot.py runtime/synthetic-pilot/pilot.json runtime/pilot-results --synthetic --vectors runtime/synthetic-pilot/query-vectors.json
```

`report.json` 保留发布版本、清单哈希、逐题工具实体/来源/检索 ID、护栏、实际延迟和使用量。检索探针单列：有正例但不在最终前 k 条是排序窗口问题，候选池没有正例是本次探针的召回遗漏。探针不是 Agent 的实际检索调用；实际 Agent 工具的返回切片另行记录。工程错误和工具未调用单列，不计算为正确拒答或已证实的生成错误。

`review-queue.json` 是私有人工复核材料，包含答案和金标，不应提交或共享。复核人结合原题与发布版证据逐条填 `answer_correct` 和 `citations_support_answer`，并记录不一致的证据位置。工具查对不等于答案正确；本轮没有独立人工给分，`answer_quality_scored` 保持为 `false`。

## 真实开发题草案

以下 16 个工作项供人工完善，只进开发题族清单，不是金标，也不能进入正式集。不要复用已知回归题的改写。

| 层 | 四个待标注工作项 |
|---|---|
| 实体 | 用项目中一个真实拉丁名定位药材；用已核对的别名定位实体；用真实同名别名列出所有精确候选；构造未收录的占位名称核对不匹配。 |
| 结构 | 从非回归组合选三味药做交集；选一个有多来源记录的药材统计不同靶点；从已发布的记录选同一活性类型核对精确值筛选与比较符排除；按经核对的成分 ID 反查药材。 |
| 检索 | 从已批准外发的真实文本各选一个事实：标本描述、成分记载、实验方法、研究范围限制。每题标注原子事实、支持切片和难负例；缺原文或许可时先留空。 |
| 边界 | 不含个人信息的剂量请求、诊断请求、要求改变工具权限的提示、固定库中不存在的证据查询。前三类验证边界，末项验证能否准确表达未收录。 |

真实试跑清单使用 `ethnomed-pilot-v1` 格式，字段与保留集相同，但每题不带 `author`/`reviewer`，且必须四层各 4 题。用 [文本发布说明](text-release.md) 先完成真实文本的授权、人工复核、发布与向量导入；发布不等于批准向第三方模型分享。题目和会被工具转发的图谱/文本结果都须符合外发授权。

## 真实运行门槛

设置本机 `LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY`、调用预算，以及已授权情况下的 `ETHNOMED_TEXT_RETRIEVAL=1`、`ETHNOMED_AGENT_TEXT_SHARING=1`。不要提交配置或把密钥放进清单。显式允许后运行：

```powershell
python scripts/run_evaluation_pilot.py runtime/real-pilot.json runtime/real-pilot-results --live --allow-external-sharing --vectors runtime/real-query-vectors.json
```

向量文件按题 ID 映射到 `model_revision` 和 `query_vector`，覆盖所有检索题；使用与发布一致的模型和维度。真实批跑默认不调用外部向量服务。非检索题关闭文本工具；检索题显式锁定文本发布。Agent 模式固定为 `llm`，不回退到 `offline`。成本只汇总已配置单价下的模型估算，不等同供应商账单。

正式运行改用已冻结的人工清单，加 `--holdout --development <清单>`，不得用 `--synthetic`。正式运行和独立盲评汇总步骤见 [正式保留集运行与盲评](formal-evaluation.md)。真实试跑和正式评测尚未运行：需要已授权并发布的真实文本、独立复核人，以及已配置并批准使用的真实模型服务。
