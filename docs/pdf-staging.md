# PDF 导入与暂存

`scripts/stage_pdf.py` 只读取本机单个 PDF，输出到 Git 忽略的 `data/ingest-staging/pdf/`。它不连接图谱，不创建候选关系或审批记录，也不修改线上发布。原始 PDF 留在原路径；暂存中保留来源键、原文件 SHA-256、页码与 Docling 项次，不保存原文件副本。

## 使用方法

```powershell
python -m pip install '.[ingest]'
python scripts/stage_pdf.py .\sample.pdf --namespace local-study --source-key sample-01
```

默认使用 Docling 原生文字层，不做 OCR、版面或表格推断。需要版面和表格时安装 `.[ingest-layout]`，提前按 [Docling 本地模型说明](https://docling-project.github.io/docling/usage/advanced_options/) 准备本地权重，再传 `--artifacts <模型目录>`。版面模式保持 OCR、远程服务和第三方插件关闭，保留 Docling 识别的标题层级及 Markdown 表格。无可用的数字文本层、超限、不完整解析或缺失页码都会失败。参数上限为 20 MiB、100 页、10,000 个解析项与 500,000 个按页计的字符，Docling 转换配置超时 90 秒。

命名空间和来源键使用小写字母、数字、下划线或连字符。相同来源键、相同 PDF 字节和相同解析模式复用已校验的包；改名后的相同字节也可复用，换命名空间不会串包。修订 PDF 或切换解析模式生成独立包，不覆盖历史。包完整校验后才移动到最终暂存目录；损坏文件不产生可供审核的包。

## 审核边界

输出仍为 `staging_only` / `extracted_unverified`。命中临床或指令规则的页、项目及临床标题下的内容分流到 `restricted_chunks.jsonl`，不能进入文本发布审核清单。分流不是安全或授权证明，原生模式尤其不能判断跨页语义。人工复核来源权利、页码、上下文和实体归属后，才适用现有 [文本发布流程](text-release.md)。已审 PDF 发布后可以用 `pdf_article` 文档类型筛选。定量表格不自动生成结构关系。

结构关系走独立的 [PDF 关系候选审核](pdf-relation-review.md) 流程。当前接收人工提交、带原文定位的药材与成分候选；接受或撤回仅更新审核库。

## 本轮验收

2026-12-08，使用隔离安装的 Docling 2.156.0、两页本机生成的合成 PDF、损坏 PDF 和真实 Docling 表格对象，专项测试 11 通过。CLI 对同一文件执行两次，均返回同一暂存包，包含 1 条研究切片和 2 条受限切片，第二次标记 `reused: true`。本次暂存验收的离线全仓测试为 179 通过、33 跳过。结构关系与来源撤回已在[两版合成图](synthetic-pdf-relation-release.md)验证；真实开放获取文章、带权重版面推理和生产图增量仍待验收。
