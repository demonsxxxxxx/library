# P20 · WeKnora Wiki 编译与来源撤回验证

2026-12-28 · Library f043dbe 工作树 · 55 试点 c541986 · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [变更记录](../CHANGELOG.md#unreleased)

## 建议与范围

继续验证 WeKnora Wiki 的主题提取、块归因和知识页生成。Library 保留原文直查、原件定位和当前修订核验。换版或撤权时，建议在搜索和回答入口立即隔离受影响的旧页，再用当前可见来源重编受影响的主题。旧版仅在允许查历史的范围内单列。原生服务的删除任务和原文权限可能在不同时间生效。

55 当前应用镜像 v0.9.1-kw-r1c 的修订标签与本地 v0.9.1 官方源码均指向 71c32af9273482e0dad013d0e3bea2f4d719516c。本机及 55 已查环境缺少独立构建所需的 Go 工具链。现有服务可以接收文本，调用发布接口会在租户内持久化资料、块和 Wiki，触发后台任务。待确认可写隔离范围。本次运行覆盖官方提示词、DeepSeek 和私有原件重查，原生排队、去重、写库、重试与清理仍待实测。生产数据写入、重解析及 OCR 请求均为 0 次。

## 复用路径

1. 已解析的纯文本走 `POST /api/v1/knowledge-bases/:id/knowledge/manual`，指定 `status=publish`。清洗后上限 200,000 字符，Go 切块后进入统一处理。默认状态为草稿。手动文档支持解析远端图片，试验输入只接受经确认的原生文字，排除远端图像引用。用原知识 ID 的 `PUT /api/v1/knowledge/manual/:id` 验换版。Library 需保留原文偏移与新块映射。[路由](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/router/routes_knowledge.go#L75) · [发布](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/knowledge_create.go#L771) · [分块](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/knowledge_create.go#L1444) · [更新](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/knowledge_process.go#L4005)
2. 单独的 Wiki 试验库需显式开启 `wiki_enabled` 和 `wiki_config.auto_generate`，指定经核对的 DeepSeek `synthesis_model_id`。将 `vector_enabled`、`keyword_enabled`、`graph_enabled` 设为 false，`embedding_model_id` 留空。默认向量和关键词均开启，目录归类也可单独使用已配置的嵌入模型。实际调用数需从任务记录复核。[索引默认值](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/types/indexing_strategy.go#L22) · [模型](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/types/wiki_page.go#L537) · [目录归类](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest_taxonomy.go#L173)
3. 首次候选提取和摘要使用重建正文的前 32,768 个 Unicode 字符。正常的块归因分支在有候选时处理分批正文块，也可发现新主题。首轮空候选会提前结束归因，首轮调用失败后采用旧提取器时会跳过归因。无可用引用的写页路径可回退到模型概述。Library 回读时应核对实际片段。[首轮](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest_batch.go#L1429) · [分块归因](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest_cite.go#L257) · [写页回退](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest_batch.go#L2253)
4. 重解析时，旧主题在新结果中缺席，原生代码仍会保留对应页面和来源引用。删除会清理来源、安排异步撤回，多来源页改写失败时可能保留原正文。旧页面、摘要、索引和缓存均须按当前来源状态检查。[重解析](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest_batch.go#L1747) · [处理删除](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/knowledge_delete.go#L202) · [撤回失败](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest_batch.go#L2386)

## 实测材料与方法

沿用 [P19 原生文字范围](SEARCH_PHASE_19.zh-CN.md#原生正文通道小样)。55 只读检查当前所有者授权、发布代次、计划、解析修订 4、路径对应的大小及修改标记、摘要与 DOCX 类型，排除有 OCR 记录的正文。P18 的 60 份 Word 全部匹配，共 2,136,299 字符，30 份超过 32,768 字符。21 份的窗口后出现修订、生效、例外等提示词，11 份至少一个提示词仅在窗口后出现。该计数按归档字符计算，原生服务重切后的偏移待测。

用 Python 在 55 内存中渲染 v0.9.1 的候选、摘要、块归因与写页模板。DeepSeek V4 Flash，温度 0.3，关闭思考，输出上限 2,600 tokens。资料仅包含获准的原生片段，模型输入以临时标签表示来源。候选与归因按临时块编号关联，页面写入和来源变更在内存回放。原生实现的重切、标题相似检索、模型去重和并发关联尚待验证。[候选模板](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/agent/prompts_wiki.go#L172) · [归因模板](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/agent/prompts_wiki.go#L260) · [写页模板](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/agent/prompts_wiki.go#L321) · [原生去重](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest.go#L2433)

### 真实片段归因与受控变更

在单份原件内取仅出现一次的行，按同行数字替换为占位符后文字相同、数值有差异配对。筛掉图片标记等内容，按汉字长度优先且文档互斥取 4 对、8 份原件。每份输入目标行和前后文各一块，共 24 块、2,628 个原文字符。两份文档间的版本方向属于实验设定。相似表述可能对应不同业务对象，原件历史关系另需核实。

- 44 个文档内主题均返回可解析的块编号，8 条目标行均被至少一个主题关联。对应两侧目标块出现相同主题标识的有 1/4 对，出现相同名称的有 2/4 对。这里衡量原始输出，主题同一性与语义支持需人工复核。
- 固定公共标题与两条原句，单独验证写页。4/4 页同时保留两条原句。轮流撤回甲或乙，8/8 次删除了被撤的完整原句并保留另一句，2/8 次仍出现被撤的数值和来源代称。这个实验提供了剩余原句，原生流程可使用剩余文档摘要。
- 首次单向模拟替换有 1/4 仍含整条旧句。随后固定同一来源代称，对四对材料分别进行两个方向的替换，比较编辑旧页与仅传当前原句重建。两个方向共享样本。旧数出现可能来自变更记录，需复核语境。

| 受控换版方式 | 出现旧数 | 保留旧句 | 出现现行数 | 保留现行原句 | 输入 / 输出 tokens |
|---|---:|---:|---:|---:|---:|
| 读旧页并同时提供撤回与新增内容 | 8/8 | 1/8 | 8/8 | 8/8 | 11,946 / 950 |
| 只用现行原句重建 | 0/8 | 0/8 | 8/8 | 6/8 | 10,930 / 621 |

### 取值和引文

从当前行遮掉一个差异数值，保留上下文。每个方向分别使用六种输入，按字符串匹配数值，另核验数值正确且返回整行与当前原句完全相同的次数。已知原句位置，题干带有原文措辞，属于局部取值诊断。仅给知识页时即使能复述整句也缺少在线原件回读证明。

| 输入 | 数值正确 | 数值正确且整行相同 | 空回答 |
|---|---:|---:|---:|
| 现行原句 | 7/8 | 5/8 | 1/8 |
| 编辑的知识页 | 8/8 | 7/8 | 0/8 |
| 重建的知识页 | 6/8 | 4/8 | 2/8 |
| 编辑页与现行原句 | 8/8 | 8/8 | 0/8 |
| 重建页与现行原句 | 7/8 | 6/8 | 1/8 |
| 空材料 | 0/8 | 0/8 | 8/8 |

另一次只读核验按指定修订从 55 重开当前归档，8/8 个遮盖位置均能唯一匹配，旧句在指定当前原件中出现 0 次。由 Library 根据已读原件提供引文，可以消除模型转述时造成的逐字差异。

### 长文选读

60 份中有 2 份匹配本次限定格式的有效期表达，均在 32,768 字符后，和前一批原件有重合。另一个编号实验候选在全文中有 11 处匹配，因歧义排除。每份取目标窗口和同一来源的两个干扰窗口，目标分别在首位和末位。三选一，选定后回读原始窗口。问题按字段生成，金额或日期等额外业务能力待测。

| 选读方式 | 选中目标 | 正确取值且引文含完整字段并在原文连续出现 |
|---|---:|---:|
| 每块前 90 字 | 2/2 | 2/2 |
| 每块关联的主题名，最多 90 字 | 1/2 | 1/2 |

两个目标块均获得归因。前 90 字均未直接出现完整字段。直接给摘要时数值正确 2/2，严格原文字段引用 0/2。给原始窗口时两项均为 2/2。空材料均拒答。2 题无法估计总体收益。全库自然问句、独立盲测、实际 Harness 回答和端到端耗时待验。

## 核验与下一步

共 124 次模型请求，网关上报 96,539 输入与 19,952 输出 tokens。所有单次请求合并的最近秩 P95 为 3,790 毫秒。该组混合知识编译、变更与问答诊断，费用需结合实际网关计价。私有证据 `Library-P20/编译验证.json` 按匿名组序记录计数、判定和用量。独立回读复算通过，文件 SHA-256 为 `5844a9dbaa0af7b1a2e40e66e8338ee3440cce1fff133d943746146e650353f3`。

下一轮建议复用 55 现有应用，在获准的独立测试租户中建立一个临时私有知识库，使用同一组纯文本片段，复核模型路由、后台任务、块与页面状态、缓存及向量调用次数。验收覆盖新增、文本修改导致原主题消失、多来源撤回、最后一个来源撤回和失败重试。按授权清理本次临时库后核对知识页、块、待处理任务与可见性。升级上游时重查手动文档处理、模板与分块上限、知识 ID 与修订映射、删除和重试语义。
