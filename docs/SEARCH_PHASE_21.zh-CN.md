# P21 · WeKnora 原生 Wiki 分块与换版验证

2026-12-28 · 55 独立 WeKnora v0.9.1-kw-r1c · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [前轮模板实验](SEARCH_PHASE_20.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

## 结论

建议保留完整归档，以章节、条款或表格为证据单元。短文可以整篇作为一个单元。编译时给模型足够的上下文理解主体、条件和例外，随后把主题与原始段落关联。检索时先打开命中的证据块，必要时补读父章节、相邻条款或原图。现行版本、授权和引用位置由 Library 按原件核对。

WeKnora 可以直接消费 Library 已解析的纯文本。正式采用前需要解决换版后旧引用残留，以及部分写页失败时文档仍标记完成的问题。建议保留全库原文检索，先用 Wiki 导航到原件。

## 输入和执行

- 55 上建立一个临时租户，仅试验账号为成员。为隔离主题归并和模型上下文，我建了两个临时私有知识库。共用同一 DeepSeek V4 Flash 模型配置，分别设置 1,800 和 170 字符的分块目标，重叠设为 0。开启 Wiki 自动生成，关闭向量、关键词和图谱索引，嵌入模型留空。原生应用的修订标签为 71c32af9273482e0dad013d0e3bea2f4d719516c。
- 依 P18 分层规则从当前所有者可见 DOCX 中取 60 份，合计 2,136,299 字符。逐份核对授权、计划、修订、变更标记及摘要，排除 OCR 记录。按 P20 规则复原 115 个同形异数候选对，取四对八份互斥文档。组序、长度及原句唯一性检查通过。P20 仅留汇总，跨次原件身份依赖抽样重建。
- 两库各发布相同的 8 个真实 Word 片段，每个由目标行与前后文拼成，长 322 至 355 字符。另各加两份虚构制度作为共享主题换版和删除对照。通过手动文档 API 发布、更新和删除，读取原生块、已发布页面与后台任务。嵌入阶段 16/16 跳过，向量记录 0。模型配置和任务记录能确认处理路径，模型网关逐请求计费、完整原件端到端问答和员工盲测仍待核验。[手动处理](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/knowledge_create.go#L1444) · [分块策略](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/infrastructure/chunker/strategy.go#L34) · [主题与证据块关联](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest_cite.go#L257)

## 同一批真实材料的分块结果

| 指标 | 1,800 字符目标 | 170 字符目标 |
|---|---:|---:|
| 实际文本块 | 10 | 30 |
| 整个输入保持一块 | 6/8 | 0/8 |
| 已发布主题能关联到包含目标原句的块 | 8/8 | 8/8 |
| 对应原始区间能复开目标句 | 8/8 | 8/8 |
| 已知目标的最短关联块总字符 | 2,585 | 818 |
| 文本块合计字符 | 2,660 | 3,014 |
| 已发布实体、概念页合计 | 46 | 47 |
| 全部主题的块引用数 / 失效数 | 50 / 0 | 65 / 0 |
| 按主题遍历引用块的累计字符，跨页面重复计数 | 14,820 | 7,124 |
| 归因批次，含任务重试 | 13 | 8 |

目标已知，逐项检查页面来源、块 ID、目标原句和当前原文区间。最短块回读量减少 68.4%。这个数值反映定位后的读取范围。整库检索能否选对目标、业务答案正确率和模型费用需单独测量。小块组有 4 块的内容长度大于原文区间长度，合计增加 354 字符。切块器可为表格保留重复表头，引用区间应回查原文。大块组仍有两份输入被拆成两块。[原生偏移处理](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/infrastructure/chunker/splitter.go#L673)

## 两项验收缺口

**重试耗尽与完成标记。** 大块组第 5 份材料一条摄取任务累计失败 6 次后进入失败归档，文档状态仍为 completed，已生成部分页面。同期捕获 6 条重写丢行保护日志和 6 条延后更新日志，涉及两个主题标识。上游会在重写丢失过多表格行时保留旧页，重试耗尽也会释放文档完成计数。小块组失败归档为 0。单轮并发样本不足以断定分块大小造成差异。按真实材料的 Wiki 处理跨度计，含重试约 176 秒与 74 秒。建议验收检查失败归档、各页发布和引用完整性。[防丢行](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_page.go#L177) · [延后写入](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest_batch.go#L820) · [重试上限](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest.go#L1353)

**换版后页面与原文分离。** 两库共享制度页先包含两个来源。修改其中一份后，现行块只含新标记，两库均保留仅含旧标记的实体页。各库 6 张相关实体或概念页共 9 条块引用，其中 3 条已无法匹配当前块。删除第一份后两个共享页均保留第二份的内容，仍各有 1 条失效引用。索引页曾短暂残留第一份的标记，完成后消失。删除最后一份后，两库中匹配对照的实体页与概念页均为 0。该过程验证的是内容换版和删除，权限撤销仍需单独验证。[重解析保留旧主题](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/wiki_ingest_batch.go#L1747) · [来源删除](https://github.com/Tencent/WeKnora/blob/71c32af9273482e0dad013d0e3bea2f4d719516c/internal/application/service/knowledge_delete.go#L202)

## 收尾与复验

先通过应用接口删除两库、移除本次模型配置中的密钥、删除模型和租户。接口软删除后仍有内容。我使用 55 隔离实例的 PostgreSQL 事务直接清理本次试验的残留副本，按租户、两库 ID、创建回执和逐表行数核对，清理 20 条资料、44 个块、127 张页面、44 个目录、403 条处理轨迹、1 条失败记录和 2 条临时库记录。复查上述表的对应记录、Wiki 修订、待办、向量和活跃成员均为 0，保留 44 条审计记录和软删除的租户、成员及无密钥模型元数据。检查范围为应用可见性和在线数据库，日志、备份与缓存物理留存另计。WeKnora 与 Library API 健康检查均通过。

私有记录 `Library-P21/原生分块验证.json` 保存匿名逐项计数、任务耗时、合成标记和清理核验。SHA-256 为 `02f1ab5c1a9c8266c2e70216ab3f61465900a1d9d698c659330ec8a584e255fd`。下一轮重点验证按现行来源重编受影响页，并在页面发布前拦截失效引用及未写入的增量。升级 WeKnora 时重查分块偏移、换版保留策略和失败归档语义。
