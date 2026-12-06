# 文档解析 revision 管线 — 技术设计

Status: proposal only. 本设计锁定模块 1 和模块 2 的架构，不授权实现、部署、迁移、发布或批量重解析。本文档自身的版本提交不属于实施授权。

2026-12-06 更新。第 1 节记录最初设计时的基线。当前普通入库已按配置支持 PDF 和 Office revision，公盘入口使用独立提取器。第 7.2 和 7.4 节给出公盘批量解析的目标设计及验收条件，第 7.5 节说明后续 Wiki 如何使用这些档案。[普通入库实现](../../../src/library/tasks/handlers/ingest_file.py) · [公盘现行契约](../../../docs/SHARE-INDEX.md)

## 1. 原始设计的基线

当前 ingest 主线：

```text
File/FileEntry
  → pipelines registry 选择解析器
  → pipeline 读取原件
  → LLM 生成 summary/description/sections/tags
  → FTS/可选 semantic index
  → 查询后 Agent 重新读取原件片段
```

现有优点：

- 原件保持只读真相；
- 已有多格式 pipeline 和 OCR 回退；
- 已有 FTS、semantic index、journal 和引用式回答；
- 任务重试、状态和前端查看已有基础。

主要缺口：

- 没有统一、不可变的完整解析档案；
- 解析结果不能复用于 summary、索引和查看；
- 重新总结或更换 embedding 可能再次读取原件；
- 图片、表格和页码定位没有统一 `asset_id`/source map 契约；
- 多格式解析质量依赖单一 pipeline，难以按内容形态选路。

## 2. 目标架构

```text
原件（只读）
  ↓
解析调度：按内容形态/页面分路
  ↓
Parser adapter（W/L/R、Library 原生或视觉模型）
  ↓
revision 目录（不可变）
  ├─ manifest.json
  ├─ content.md
  ├─ source-map.jsonl
  ├─ assets/
  ├─ tables/
  └─ optional/parser-native.json
  ↓
Library 后处理
  ├─ summary/sections/description/tags
  ├─ 摘要及元数据索引
  ├─ 可选 semantic index / sqlite-vec
  └─ SearchHit 契约
  ↓
查看与 Agent 精读
  ├─ Markdown 范围
  ├─ asset
  ├─ source map locator
  └─ 原件 page/sheet/slide
```

边界原则：

1. 原件不被解析器修改。
2. revision 不被索引写入反向修改。
3. 产品 Chunk/DocItem/Hybrid 不进入 Library 公共模型。
4. summary、tags、embedding 都是 revision 的派生数据。
5. 查看器和索引读取同一份 revision。

## 3. revision 数据契约

### 3.1 目录

```text
document-revisions/<revision_id>/
  manifest.json
  content.md
  source-map.jsonl
  assets/<asset_id>.<ext>
  tables/<table_id>.json
  optional/parser-native.json
```

首期使用 Library Home 下的本地目录；后续可迁移到对象存储。目录一旦 active 不得原地修改。

### 3.2 manifest.json

```json
{
  "revision_id": "uuid",
  "file_id": "uuid",
  "entry_id": "uuid",
  "source_version": {
    "sha256": "...",
    "size_bytes": 0,
    "mtime": "..."
  },
  "parser": {
    "route": "text|layout|ocr|mixed",
    "name": "weknora-docreader|docling|deepdoc|library-native|vision-model",
    "version": "...",
    "config_digest": "..."
  },
  "input": {
    "filename": "report.pdf",
    "mime": "application/pdf"
  },
  "coverage": {
    "units": "page|sheet|slide|document",
    "total": 20,
    "processed": 20,
    "failed": [],
    "partial": [],
    "image_count": 12,
    "table_count": 4
  },
  "status": "parsed|partial|failed",
  "warnings": []
}
```

要求：

- `parser.config_digest` 能区分模型、OCR 开关、语言、表格选项等关键配置。
- `coverage` 按格式选择单位；PDF 按页，XLSX 按 sheet，PPTX 按 slide。
- `status=partial` 必须有失败或低覆盖记录，不能静默当作完整。

### 3.3 source-map.jsonl

每行一个 Markdown 范围到原件位置的映射，不是通用 Block：

```json
{
  "source_map_id": "map-42",
  "revision_id": "revision-1",
  "kind": "heading|paragraph|table|image|page|slide|sheet|row",
  "content_start": 1820,
  "content_end": 2088,
  "title_path": ["第三章", "实验结果"],
  "locator": {
    "type": "pdf|docx|xlsx|pptx|html|md|image",
    "page": 12,
    "bbox": [0.12, 0.24, 0.86, 0.38],
    "paragraph": null,
    "sheet": null,
    "cell": null,
    "slide": null,
    "shape": null,
    "quote": null,
    "mapping": "exact|partial|quote-only"
  },
  "asset_ids": [],
  "table_id": null,
  "quality": {
    "engine": "text_layer|ocr|native|vision",
    "partial": false
  }
}
```

约束：

- `content_start/end` 使用 `content.md` 的字符偏移。
- 没有 bbox 时写 `null`，不得补造。
- `mapping=partial|quote-only` 时前端必须提示定位不确定。
- 同一内容范围可以有多条映射，但必须指向同一 revision。

### 3.4 assets

```text
asset_id: 内容寻址或稳定 UUID
asset bytes: 原图/裁图/页面图
asset metadata: mime、宽高、来源页/区域、sha256
```

Markdown 引用：

```markdown
![图3：层析曲线](kb-asset://asset-003)
```

查看器通过受控 asset API 获取字节；不在 URL 暴露管理 token，不把 base64 写入 Markdown。

### 3.5 tables

简单表格可只用 HTML table。复杂表格保存：

```json
{
  "table_id": "table-1",
  "grid": [[...]],
  "merges": [{"row":0,"col":0,"rowspan":1,"colspan":2}],
  "locator": {"page": 12, "bbox": [...]},
  "source": "native|ocr|tsr"
}
```

## 4. 解析路线

### 4.1 五条路线

| 路线 | 适用 | 输出重点 |
| --- | --- | --- |
| 文字结构 | DOCX/XLSX/PPTX/HTML/MD/TXT；简单文字层 PDF | 原生段落、表格、sheet/cell、slide/shape |
| PDF 版面 | 双栏、复杂文字层、表格/图表页 | reading order、page/bbox、表格结构 |
| 图像识别 | 扫描 PDF、图片文档、无可靠文字层的页或区域 | 视觉模型直接读图；转录 Markdown、页/区域定位和不确定项 |
| 混合页 | 同一 PDF 含文字页、扫描页、复杂页 | 逐页选择路线并合并 |
| 视觉增强 | 已提取的图片/图表/曲线 | OCR/caption/VLM enrichment |

### 4.2 PDF 路由

```text
PDF
  → 页面是否有可靠文字层？
     ├─ 否 → 视觉模型直接识别整页图
     └─ 是 → 按版面复杂度选择原生文字或 PDF 版面解析
              └─ 有未覆盖且需要识别的区域 → 视觉模型补读该区域
  → 合并原生文字与视觉转录，记录页级覆盖和来源
```

独立图片直接走图像识别。送模使用实际页图或裁图，不要求先过 PaddleOCR 或 MinerU。首期优先接入 `deepseek-v4-flash`，调用前依文档策略检查该模型是否允许接收内容；不能调用则记录原因，不自动改发到未经授权的服务。

视觉转录进入统一 `content.md`，用 `source-map.jsonl` 回链原件。可定位到整页或已知裁剪范围；没有可靠的文字框就不生成字级坐标。路由结果、模型标识、覆盖率和警告写回 manifest 的页级状态。看不清的内容保留待核验；超时或截断按缺失、部分覆盖或失败记录。

视觉转录与视觉增强分开：前者恢复图像中的可见正文；后者是可选的图注或描述，不覆盖原文。

### 4.3 混合页合并

同一 revision 内允许不同页使用不同 adapter。合并前必须：

1. 按页排序；
2. 校验页数覆盖；
3. 合并 Markdown 并重算字符偏移；
4. 重写 source map 的 `content_start/end`；
5. 保留每页 engine、coverage 和 warnings；
6. 对重复页或缺失页报错，不静默拼接。

## 5. 解析器适配器

### 5.1 接口

```text
parse(source_ref, options) -> ParsedDocument

ParsedDocument:
  markdown_text
  source_map_entries
  assets
  tables
  coverage
  warnings
  parser_native_sidecar
```

适配器职责：

- 读取原件或受控转换件；
- 生成 Markdown；
- 生成 source map；
- 提取图片和表格；
- 报告覆盖率和失败；
- 可选保存原生 sidecar。

适配器禁止：

- 写 FTS/向量；
- 调用 summary/embedding；
- 修改目录、标签和原件；
- 写用户可见数据库；
- 决定查询返回结构。

### 5.2 adapter 位置

首期建议隔离在 parser worker 或独立服务中，通过任务输入/输出目录交换产物。不要在其他产品的数据库事务内直接调用 Library ORM。

## 6. W/L/R 接入边界

### 6.1 W：WeKnora/docreader

```text
原件 → docreader builtin → 原生文字、基础版面、页图和源定位
     → Library 逐页判断与合并 → content.md + source-map + assets/tables
                           └─ 需读图且获准 → Library 视觉模型
```

| 页的形态 | W 路线如何处理 |
| --- | --- |
| 可靠文字层、简单版面 | 使用 docreader 的文字、阅读顺序和可验证的 SourceLocator；不送图。 |
| 无可靠文字层 | 复用 docreader 渲染的扫描页图和物理页号。Library 检查送模权限后调用视觉模型，转录按页归档。 |
| 同页印刷文字与手写/图像并存 | 保留可靠原生文字。Library 仅对已定位、未覆盖的区域补读；不把整页转录叠进原文。无法定位缺口时标记待补读。 |
| 双栏顺序异常、复杂或跨页表格 | 进入复杂版面检查。优先用 Docling 做同页对照；未通过验收前不自动切换。没有可靠结构时保留可核实的文字与原页，标记结构未覆盖。 |

固定版本的 docreader builtin 以图像面积和文字长度逐页判定 `scanned` 或 `text`，这只是 Library 路由信号，不是混合区域或表格结构的真值。在首轮混合 PDF 中，W 的扫描页仅出图，双栏有同行拼接，表格值可读但未形成网格。因此不得以 W 判为 `text` 就跳过缺口检查，也不能用视觉转录补出未经核实的行列或精确 bbox。

只取 docreader 可验证的 Markdown、图片、表格、SourceBlocks、SourceLocator 和警告。偏移需按最终 `content.md` 重算；图片要映射为 Library asset。固定 parser 版本和依赖，逐格式核对定位，不假定 AnyDoc 已启用。不接 WeKnora Go 侧 OCR/VLM 后处理、索引、Knowledge/Chunk 或权限模型。

### 6.2 L：LinkSense/Docling

接入：

```text
原件 → Docling Serve → Markdown + Docling JSON + 图片 ZIP
     → Library adapter → revision
```

只取：

- Markdown；
- DoclingDocument JSON；
- 图片资产；
- reading order、provenance、bbox；
- checkpoint 和阶段状态作为设计参考。

不取：

- LinkSense workspace/ES；
- Hybrid parent/child chunk 作为公共模型；
- LinkSense 应用层代码或许可证受限部分。

风险：

- Docling 服务和模型资源；
- 旧 Office 需要 LibreOffice/Unoserver 转换；
- provenance 到 Library locator 的映射；
- 图片 ZIP 与 asset_id 的稳定映射。

### 6.3 R：RAGFlow/DeepDOC

接入：

```text
PDF → 固定版本 DeepDOC → 页面/区域/表格/OCR 结果
    → Library adapter → revision（仅用于对比或 PDF 专用 adapter）
```

只取：

- 页级文字和 OCR；
- 区域/bbox；
- 表格结构；
- 图片/crop；
- page/position。

不取：

- 完整 RAGFlow ingestion；
- ES chunk、MinIO bucket 目录；
- MySQL/Kvrocks 和 RAGFlow 任务模型。

风险：

- 与当前 Go v1.0.0 镜像和源码版本绑定；
- 脱离 RAGFlow 运行环境后的可复现性；
- DocItems JSON 的持久化范围；
- 资源消耗和部署复杂度最高。

## 7. 数据模型与任务流

### 7.1 新增逻辑对象

```text
document_revision
  revision_id, file_id, entry_id
  source_sha256, parser_name, parser_version, config_digest
  route, status, coverage_json, manifest_path
  created_at, activated_at, superseded_by
```

首期可以先只落文件系统 + 现有文件表字段；是否新增表在实现阶段再定。任何 schema 变更必须同时更新 `db/bootstrap.py` 和 alembic revision。

### 7.2 解析完成与发布

公盘构建以单文件解析档案为交付单位。同一文件的正文、覆盖记录和来源映射通过校验并能按固定 revision 回读，才记入该次解析结果。下图是拟实施的公盘流程。

```text
来源根 + 相对路径 + 本次观测到的文件版本
  → 在该来源允许的解析器中选路
  → 写入私有暂存区，校验正文、覆盖记录、来源映射和引用的资产
  → 回读并登记文件结果，分别统计完整档案和部分档案
  → 整轮清单核对及来源会话释放成功后，原子发布本轮清单
```

文件解析结果与整轮清单分别提交。构建进程可回读暂存档案作校验。用户按 revision 复查时，读取入口核对当前来源和已发布清单。部分档案列明已覆盖范围和原因。覆盖不足或解析失败时，清单标明本次源版本与上次验证通过的版本，供使用者追溯。摘要、检索索引和 Wiki 属于后续任务，各自绑定输入 revision。它们的状态独立于解析验收。

### 7.3 幂等

- 同一原件 + 同一 parser config digest 可以复用已有 revision。
- 不同配置或不同解析器必须生成新 revision。
- 任务重试不能产生重复 active revision。

### 7.4 公盘全量解析

**现状。** 公盘服务单轮限制为 5,000 个目录项、2 GiB 源文件和 32 MiB 派生文本，运行窗口为 30 分钟。Broker 读取并传送受支持文件，API 收齐字节后按哈希决定是否重解析。解析结果先累积在内存，单个损坏文件可能终止整轮。轻量提取器在混合 PDF 的预览里标记缺文字页和解析失败页。用于本地抽样的原生 revision 解析器另存结构化覆盖记录，可按物理页或 Word 段落、表格复查。[Broker](../../../scripts/share_index_broker.py) · [公盘服务](../../../src/library/share_index/service.py) · [现有提取器](../../../src/library/share_index/extract.py) · [本地抽样入口](../../../docs/SHARE-INDEX.md#pilot-a-local-word-and-pdf-sample)

| 实施顺序 | 需要交付的能力 | 验收方法 |
| --- | --- | --- |
| 1. 盘点来源 | 在批准的只读子树内流式记录来源根、原始相对路径、父目录、格式、大小和可用的变更标识。分别记录文件和目录，以及列举失败的范围。 | 按目录和格式核对文件数、字节数及未读目录。一次完整枚举确定本轮文件总数。 |
| 2. 先跑代表样本 | 按盘点结果选主要格式和已知难例。复用 revision 的正文、定位和覆盖契约，按公盘策略选用本地解析能力。只有获准的派生材料进入私有档案。 | 从正文区间回到同版 PDF 页、Word 段落或表格。用混合扫描页、跨行列表格、图片 Word 和业务依赖的页眉字段，核对原件、档案和覆盖说明。 |
| 3. 分批跑全量 | 按文件数和字节数双重限制每批，持久化清单进度与经校验的派生产物。重连后用新凭据重新确认来源和版本，再复用已完成项。单文件解析错误进入失败清单，其余文件继续。 | 用超过一万份的合成目录验证分批、中断续跑及单文件重试。对真实运行报告每种格式的耗时、读入字节、重试和覆盖情况，据此调整批量大小。 |

**文件结果。** 在枚举完整且所有文件处理结束时，文件总数应等于完整、部分、失败和暂不支持四类之和。已复用的档案按其原有覆盖状态计数，另报复用数。PDF 逐物理页记录处理方式和结果，对无文字层的页标明待识别或经核实为空白。表格数字应能回到相应行列。Word 正文图片、页眉页脚的覆盖按实际解析策略披露。有结果记录说明文件已处理，代表样本回读才检验内容质量。

**增量与来源身份。** 相同字节出现在不同目录时，为每个路径保留独立的来源记录。复用解析产物须匹配已核实的内容、解析器版本、配置及来源的处理策略，并保留可验证的定位。只有来源提供可靠的内容变更标识，才可提前省去未变文件传输。大小和修改时间可用于筛选待核验项。首次增量验收应覆盖同大小同时间的内容替换、同名异目录，以及解析器升级后的重解析。

**发布与恢复。** 暂存只保留可复用的派生材料和进度，原件及凭据保持瞬时。读取前后核验文件版本，扫描完成并收到 Broker 卸载确认后才发布。完整清单可以列出损坏文件及其失败原因。同一来源中途失联、列举失败或已知路径消失时，保留带时间戳的上一次成功清单，显示本轮未完成。清空或更换来源绑定时，撤销旧任务的发布资格并使旧档案和暂存记录对新读取不可见。恢复测试应覆盖清空后旧任务回写、重连后文件变化、可见目录收窄，以及两份正常文档之间夹有损坏文档四种情形。[私有公盘约束](../../spec/backend/private-share-index.md)

### 7.5 从解析档案到知识 Wiki

Anthropic 的 Knowledge Wiki 示例先按批提取事实，再核对证据、整理冲突，查询时只读已构建的 Wiki。它会用运行记录核对每批预期输入是否被读取。Library 将这个方法用于两个阶段。[官方示例](https://github.com/anthropics/claude-quickstarts/blob/4a4224bdf/managed-agents/knowledge-wiki/README.md#L37-L42) · [运行核对实现](https://github.com/anthropics/claude-quickstarts/blob/4a4224bdf/managed-agents/knowledge-wiki/utilities.py#L1355-L1435)

**第一期验收引用能否回到原件。** 从抽样清单选一段带数字的 OCR 正文，沿相对路径、固定 revision 和 `source_map_id` 找回同一段转录，打开原 PDF 的物理页核对数字，并保留该页的识别方式和复核提示。Word 用段落或表格定位。这个检查复用现有清单和 source map。Anthropic 的 Messages API 对 PDF 中提取的文字按页引用，对传入的纯文本按字符引用。后续即使传给模型的是逐页转录文字，Library 仍用自己的映射还原原页码。[本地抽样入口](../../../src/library/document_revisions/parse_sample.py) · [档案回读](../../../src/library/document_revisions/archive.py) · [Anthropic 引用规则](https://platform.claude.com/docs/en/build-with-claude/citations#how-citations-work)

**第一期验收覆盖缺口能否解释。** 用同一份混合 PDF 核对有字可回读、已核实空白、OCR 失败三种页。后两者目前都可能记为 `failed`，原因分别见 `blank_page_verified` 和 OCR 错误记录。第二期要给出“该目录没有这项记录”或“已列全”的结论，先核对该目录的预期清单、实际读过的 revision 和相关页的覆盖情况。若搜索零命中且相关页识别失败，回答应说明“在已读范围内未找到”，并列出待核对的路径和页码。单文件失败仍按第 7.4 节登记，其余文件继续解析。[原生解析器](../../../src/library/document_revisions/native.py) · [官方示例对缺失批次的处理](https://github.com/anthropics/claude-quickstarts/blob/4a4224bdf/managed-agents/knowledge-wiki/prompts/lead_system.md#L5)

**第二期按目录发布和更新 Wiki。** 每次构建绑定来源根、授权目录子树和输入 revision 清单，查询只读对应范围的已发布版本。每项结论保留证据定位。两份文件给出不同金额时，分别列出金额、口径、日期和出处。有明确更正依据时才标记替代关系，保留旧值和依据。业务生效日取自原文，公盘修改时间只表示文件观测。来源更新时，沿引用找到需要复核的结论。来源访问范围收窄时，包含已撤回内容的旧 Wiki 页面也应退出该范围的查询。[官方整理规则](https://github.com/anthropics/claude-quickstarts/blob/4a4224bdf/managed-agents/knowledge-wiki/prompts/organizer_system.md#L13-L19)

**第二期验证 Wiki 的增益。** 在相同授权目录、相同 revision 和同一组问题上，对照“直接搜索解析正文”与“同时使用 Wiki 和正文搜索”。题集分别检查单文件精确查值、跨文件版本冲突、同名文件分属不同目录，以及扫描页缺失时的回答。核对答案和原文引用，记录越界引用、遗漏、查询耗时及成本，并单列 Wiki 构建和更新开销。Anthropic 在内部文档上的实验发现，Wiki 对跨文件综合问题帮助更明显，直接搜索仍是有价值的基线。Library 的取舍以公盘样本的结果为准。[Anthropic 的 Wiki 与搜索对照实验](https://www.anthropic.com/research/components-of-agent-memory)

## 8. 双路检索与查询（模块 3 首期范围已确认）

两个入口可独立使用，不在本任务实现：

```text
第一层：summary / metadata / sections → 候选文档和候选页面
第二层：revision/content.md → 正文命中范围
source-map → PDF页/Word段落/Excel单元/PPT slide
```

首期边界：

- 保留现有摘要/元数据导航和可选摘要向量；
- `content.md` 作为第二层正文搜索面；
- 主题查询可先搜候选；找精确原文或要求列全时可直接搜用户指定且有权访问的范围，摘要不作硬过滤；
- 首期支持字面匹配和受控正则；全文 FTS/BM25、正文向量和 rerank 待评测；
- 接入原文精读并核验引用，报告缺页和未覆盖文档；
- 内部 segment 可选，必须可重建；
- `SearchHit` 未来应返回 document、revision、content range、source map、locator 和 assets；
- 查询不得依赖产品 Chunk ID。

详细讨论见同目录 `module-03-retrieval-discussion.zh-CN.md`。

## 9. 前端边界（模块 4 边界）

- Markdown/HTML 图文阅读；
- 图片通过 asset API；
- 复杂表格用 tables sidecar 渲染；
- PDF 跳页，后续 bbox overlay；
- Office 跳 sheet/slide/paragraph；
- quote 重复或 partial 时提示定位不确定；
- 原件核验与阅读投影使用同一 revision。

## 10. 实施阶段

### 阶段 0：样本与基线

固定样本和评分表；记录当前 LLM 直读线路的结果作为基线。

### 阶段 1：revision 档案

实现 revision 目录、manifest、content.md、source-map、assets、tables 和 adapter 接口。先用 Library 原生解析器打通一份 PDF 和一份 DOCX。

### 阶段 2：W/L 对比

在隔离环境分别运行 WeKnora/docreader 和 Docling，转换为同一 revision 契约，按评分表对比。

### 阶段 3：R 基线

用固定版本 RAGFlow/DeepDOC 对同一批 PDF 生成质量基线，不接入完整 RAGFlow。

### 阶段 4：summary 与索引

基于 revision 生成 summary/sections，验证更换 prompt/embedding 不重新解析。首期独立正文搜索使用字面匹配和受控正则，不以正文 FTS5 为前提。

### 阶段 5：查看与 Agent

实现 Markdown 图文阅读、asset API、表格渲染、原件定位和 Agent 按范围精读。

### 阶段 6：切换策略

按格式或目录决定使用旧线路还是新线路；保留回退开关。

## 11. 风险与缓解

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| 解析器质量不稳定 | 错误 summary/索引 | 固定样本对比、覆盖率、partial 标记、旧 revision 保留 |
| 混合 PDF 拼接错误 | 阅读顺序和定位错乱 | 页级路由、页数校验、重算字符偏移 |
| 图片/表格丢失 | 查看和引用不完整 | asset/table 清单校验，缺失即 partial |
| 定位坐标不统一 | 前端跳转错误 | 统一 locator schema，逐格式验证，partial 明示 |
| 服务依赖过重 | 部署和维护成本 | 隔离 adapter，先对比后选型，不引入完整产品 |
| 许可证限制 | 不能直接复用代码 | 只参考设计和调用独立服务，不复制受限代码 |
| 双线路并存复杂 | 行为不一致 | 明确线路开关、按格式/目录切换、保留 fallback |

## 12. 验收与证据

- 单份 PDF/DOCX/XLSX/PPTX 的 revision 产物可回读。
- W/L 对比有原始输出、评分表和失败样本。
- R 的 PDF 基线有页级结果和定位证据。
- summary 可从 `content.md` 重建。
- 索引重建不影响 revision。
- 前端能按 content range 和 locator 打开阅读和原件。
- 未执行实施代码提交、发布、部署、批量重解析或公盘写入。

## 13. 开放问题

1. revision 表是首期新增，还是先复用现有 File 字段和目录？
2. W/L 对比由哪个隔离运行环境承载，模型和版本如何固定？
3. 混合 PDF 的页级路由阈值如何定义（文字覆盖率、页图比例）？
4. 复杂表格首期是否只支持 HTML table + sidecar，还是直接做结构化单元格？
5. bbox overlay 是否进入首期，还是先做页级跳转？
