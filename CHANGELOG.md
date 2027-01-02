# Changelog

## Unreleased

### Fixed

- 2027-01-02 · [P46 检索与引文复核](docs/SEARCH_PHASE_46_EFFECT.zh-CN.md) 修复项目目录查空、排除格式被当作必选、文件名被误识别、回复件排在通知原件前及改写回退丢失引文。定向 Python 142 项、Node 22 项通过。扩展测试与修复前有相同的 58 项失败。

### Changed

- 2027-01-02 · [P46 检索架构收敛](docs/SEARCH_PHASE_46_DESIGN.zh-CN.md) 按 #21 先约束同一路径的项目和格式，再截断；保护原问证据和既有锚点预算，结构化意图及错误补搜安全降级。新增 10 项 Python、2 项 Node 通过；[效果、对照与未跑项](docs/SEARCH_PHASE_46_EFFECT.zh-CN.md)。

- 2027-01-01 · [P45 自然语言检索理解](docs/SEARCH_PHASE_45.zh-CN.md) 私有工具增加 `rewrite_terms`，首次搜索保留原问并融合至多两条正式候选短语，地区范围在检索截断前执行。无新索引、模型服务或授权扩张；定向 122 项、Node 17 项通过，扩展回归相同 57 项基线失败；真实模型生成和端到端验收待做。

- 2027-01-01 · [P44 发布一致性与同步复核](docs/SEARCH_PHASE_44.zh-CN.md) 记录所有者专用构建范围。连续 12 次实测有 1 次遇到索引换版，随后重新搜索成功，旧候选失效。

- 2027-01-01 · [P43 工具启动与事实问句](docs/SEARCH_PHASE_43.zh-CN.md) 上传库依赖改为按调用点加载。支持按动作查日期和列举式字段补查。513 项 Python、16 项 Node 回归通过，2 项平台跳过。隔离 Linux 另测进程信号和文件描述符行为。

- 2027-01-01 · [P42 私有所有者会话](docs/SEARCH_PHASE_42.zh-CN.md) 独立 stdio 会话复用 MCP 分发和私有索引，默认仅定位，由受信宿主明确选择是否允许已授权原生 Word 回读。默认拒绝读文、同一会话重读、来源和权限复核通过。PDF 物理页需要持有现有独占租约的进程。

- 2027-01-01 · [P41 自然问句补搜与多轮验收](docs/SEARCH_PHASE_41.zh-CN.md) 原问查空后用 SQLite FTS5 查找三字词重叠，再按标题与开头重排。相关候选只供选读，精确短语优先。独立合成留出集首轮 19/24，增加一次 Agent 调查后 23/24。词序变化仍会漏召回。

- 2026-12-31 · [P40 R5 集成与基线](docs/SEARCH_PHASE_40.zh-CN.md) 保留两版已发布正文和 OCR 断点，集成检索、授权与回读。423 项通过，1 项平台跳过。首次独立合成测试中 22 道可答题都未集齐原件，促使下一阶段改进召回。

- 2026-12-31 · [P39 检索反例和开源复用](docs/SEARCH_PHASE_39.zh-CN.md) 范围过滤后继续补查。在结果限额前约束项目和阶段，查通知原件时降低回复件排序。307 项 Python 和 16 项 Node 回归通过。WeKnora DocReader 为直接复用，SAG-Wiki 为独立对照，检索规则由 Library 实现。

- 2026-12-31 · [P38 轻量授权复核](docs/SEARCH_PHASE_38.zh-CN.md) 在已有私有状态接口上提供 view=authorization。按来源复核当前授权，默认完整状态用于设置页。来源不符、未授权、授权失效与禁用统计查询的回归通过。仍须读前和交付前两次检查。

- 2026-12-30 · [P37 同步与检索耗时](docs/SEARCH_PHASE_37.zh-CN.md) 分段计时区分搜索、读前授权、引用复核和全库统计。两个开发样例的授权检查耗时占比超过四分之三，下一阶段将授权视图与完整统计分开。

- 2026-12-30 · [P36 证据排序与发布修订](docs/SEARCH_PHASE_36.zh-CN.md) 按排名融合多短语，优先选择不同摘要的可读原件。对照读取器实际发布修订。293 项 Python 和 16 项 Node 回归通过。检索覆盖依赖已发布正文。

- 2026-12-30 · [P35 事实问句与项目补搜](docs/SEARCH_PHASE_35.zh-CN.md) 原问查空时提取事件和字段。目录问题通过项目范围定位。历史开发题找回三条目录线索。候选覆盖与事实答对分别统计。

- 2026-12-29 · [P34 授权写回与错误分级](docs/SEARCH_PHASE_34.zh-CN.md) 连接确认后，仅对写回时的 SQLite 忙错误在五秒内有限重试。每轮复核来源和状态。2.8 秒读锁下单次认证后恢复。撤权与过期会话测试通过。失败原因不明确的旧授权需所有者重新确认。

- 2026-12-29 · [P33 路径与正文候选](docs/SEARCH_PHASE_33.zh-CN.md) 按当前授权目录融合路径和正文，前三位优先安排正文候选。路径 ID 仅供定位。193 项 Python 和 15 项 Node 回归通过。读文及引文须绑定原件。

- 2026-12-29 · [P32 原问检索与证据页定位](docs/SEARCH_PHASE_32.zh-CN.md) 文种补搜保留物理页线索。限定范围内用文件标题和开头交叉定位。185 项回归通过。文种命中页仍须核实是否包含答案。

- 2026-12-29 · [公盘正文跨版本发布](docs/SHARE-READER-PUBLICATION.md)：保留已发布 R4 命中和原页定位，按路径核验并切换 R5，分开保存 OCR 断点与可复用页面结果。公盘和本地同步回归 340 项通过，2 项平台相关用例跳过。生产副本与授权验收待完成。

- 2026-12-29 · [R5 解析候选](docs/WEKNORA_INGEST.md#upgrade-from-revision-4) 固定 WeKnora v0.9.3。更新模拟 PDF 的真实上游导出，保留同页重叠与跨页错误的验证。126 项通过、7 项跳过。新旧索引切换前需核实历史正文及 OCR 覆盖。

- 2026-12-29 · [R4 解析恢复](docs/SHARE-INDEX-BROKER.md#opt-in-to-selected-text-extraction) 将应用和 DocReader 环境统一到 python-docx 1.2.0、pypdf 6.14.2，保留 v0.9.1 及 R4 检索。过滤 macOS 附属文件，区分资源超限与硬限制，保留 OCR 断点并按文档完整发布。定向测试 288 项通过、7 项跳过，隔离容器验证混合 PDF、Word、加密跳过及超过 512 KiB 的正文。

- 2026-12-29 · [P31 公盘检索切换与原页验收](docs/SEARCH_PHASE_31.zh-CN.md) 将 55 的 share-index 切换到 f41ccfc，五道原问在线累计返回 22 个 PDF 候选。独占验收进程完成 5 次真实首页回读与 5 次同页复开。22 个候选均缺页码提示，目标页和业务回答待验。

- 2026-12-29 · [P30 公盘 PDF 单页回读与引用复开](docs/SEARCH_PHASE_30.zh-CN.md) 为所有者私有 MCP 增加按候选 ID 读取物理页的可选能力，宿主在同一会话复开并校验图像指纹。Python 定向 181 项、Node 15 项通过，合成文件跨进程联调通过。55 现行入口 5 题均查空，候选版只读回放共定位 22 个 PDF 候选。真实取页受独占授权限制，视觉问答待验。

- 2026-12-29 · [P29 DocReader 环境恢复与 PDF 原页验证](docs/SEARCH_PHASE_29.zh-CN.md) 补齐本地测试虚拟环境的 NumPy 及 Office 读取依赖。P28 原测试集 165 项通过，扩展回归 196 项通过、1 项需在 Linux 验证。合成 PDF 的三个物理页与两个越界页检查均通过。

- 2026-12-29 · [P28 目录词典与自然问句补搜](docs/SEARCH_PHASE_28.zh-CN.md) 零命中时按明确的文种补搜。55 隔离回放的历史题有候选数从 21/40 增至 26/40，私有工具适配器从 17/40 增至 22/40。定向测试 164 项通过，1 项受本机解析依赖阻塞，55 合成补验四项符合预期。

- 2026-12-29 · [P27 路径编译与标题排序](docs/SEARCH_PHASE_27.zh-CN.md) 在问句检索截断前区分标题、版本日期后缀和目录命中。55 只读对照中，留出标题前五命中 36/40 → 40/40，40 条历史原问前五相同。本机定向测试 104 项通过，1 项缺少解析依赖，55 合成补验四类样本通过。待验业务问法与尾延迟。
- 2026-12-29 · [P26 路径与单文档编译范围](docs/SEARCH_PHASE_26.zh-CN.md) 将知识编译重点调整为路径初筛和单份原件内的证据定位，暂停跨文档知识编译。更新架构图和验收口径，两阶段的真实业务收益待测。

- 2026-12-29 · [P25 Library 总架构与对外工具清单](docs/SEARCH_PHASE_25.zh-CN.md) 汇总数据路径、模型职责、工具参数与调用示例。核对 55 主 API、私有索引和本地注册表，按 74 条 OpenAPI 路径列出 81 项操作，补齐内置工具文档中的 finish_research。

- 2026-12-29 · [P24 安装包与私有检索宿主](docs/SEARCH_PHASE_24.zh-CN.md) 增加隔离宿主的内存回读与跨进程引文复验。6 项 Node 测试通过，新版安装包 14 次合成调用符合预期。企业登录成功，UAT 桌面模型目录返回 HTTP 422，真实模型自主调查待验。

- 2026-12-28 · [P23 Harness 会话隔离](docs/SEARCH_PHASE_23.zh-CN.md) 用同一合成索引验证独立 Agent 作用域与真实 stdio 工具调用。14 次调用符合预期，含 5 次预期拒绝。桌面接入和模型自主问答待验。

- 2026-12-28 · [P22 Agentic Search 私有工具](docs/SEARCH_PHASE_22.zh-CN.md) 支持独立会话原问检索、短语补搜、按候选 ID 批读和宿主整组引用核验。82 项定向测试通过。55 真实原问回放核验 12/12 条引文，CLI 回归缺 glowpy，Harness 自主问答待验。

- 2026-12-28 · [P21 WeKnora 原生 Wiki 验证](docs/SEARCH_PHASE_21.zh-CN.md) 两组各定位 8/8 条已知原句，最短回读合计 2,585 与 818 字符。记录一项重试耗尽、换版残留和试验数据清理。员工问答收益待验。

- 2026-12-28 · [P20 WeKnora Wiki 编译与来源撤回](docs/SEARCH_PHASE_20.zh-CN.md) 核验已有解析文字的手动文档入口。8 份真实 Word 的目标块均获归因，8 次双向模拟换版中只用有效来源重建的旧数残留为 0 次。复算 124 次模板与问答请求，原生租户写入和完整任务链待验。

- 2026-12-28 · [P19 解析 OCR 与视觉补读](docs/SEARCH_PHASE_19.zh-CN.md) 明确后台解析、检索定位和授权看图的边界。40 项定向测试通过，重复检索新增识别调用 0 次。DeepSeek 和 SAG Decisions 完成 Word 原生字段小样核验，公盘原页视觉交付待验。

- 2026-12-27 · [P18 同源对照与复用选型](docs/SEARCH_PHASE_18.zh-CN.md) 在 42,003 份公盘正文上回放 Library，SAG 原生快搜重排 65 份实际候选。固定合成候选后，原文、Tree、Wiki Map 与 WeKnora 线索均答对 14/17，完整引证 11/17。另验五组写页与撤回，真实原文模型编译待核。

- 2026-12-27 · [P17 既有主题与增量归并](docs/SEARCH_PHASE_17.zh-CN.md) 在合成 WikiPilot 中合并同主题的独立出处，保留草案与生效差异，撤权或换版时重算关联。45 份回执的跨文档主题从 3 个增至 8 个，保留 94 条引文。103 项定向测试通过。真实问题收益和 Harness 私有回读待验。

- 2026-12-27 · [P16 原文全库检索与 DeepSeek 主题页](docs/SEARCH_PHASE_16.zh-CN.md) 在 42,003 份已解析档案上验证空结果补查，三读集齐历史条件从 11/25 到 13/25。合成知识页逐条定位 94 段原句，按原件修订及文号冲突限制跳转。179 项定向测试通过。真实文档模型通道与业务答案待验。
- 2026-12-27 · [P15 召回前扩词与原件回读](docs/SEARCH_PHASE_15.zh-CN.md) 在合成回放中保留原问，按同主体的唯一别名补充正式词，并核对引文边界。210 项定向测试通过。P8 三读集齐从 16/17 增至 17/17，P5 保持 15/15。短词补测有 2 次语境误扩。
- 2026-12-27 · [P14 公盘问句、页码定位与知识关联回放](docs/SEARCH_PHASE_14.zh-CN.md) 在项目和阶段范围内优先核对文件名，按页内短语定位，重开合成知识库后复核文号与读序。200 项定向测试通过。固定快照有候选的问题从 7/40 增至 21/40，合成题三读集齐从 13/17 增至 16/17。试点当前运行 P13。
- 2026-12-27 · 修正企业在线模型的配置说明，将编译任务恢复移到合成编译入口，私有镜像排除实验模块。157 项定向测试通过。试点已部署 `c541986`，完成备份、授权与原件下载核验。同一停机快照上的一条已知原问从 0 条变为 8 条，两份目标原件排第 1、2 位。[P13 发布记录](docs/SEARCH_PHASE_13.zh-CN.md)
- 2026-12-27 · [P12 私有知识存储](docs/SEARCH_PHASE_12.zh-CN.md) 在合成公盘索引中验证知识任务、引文定位、增量更新和撤权失效。相同授权恢复时保留有效关联。115 项定向测试通过，54 份历史输出的回放与内存原型一致。补充试点 PostgreSQL 主库与 SQLite 公盘索引的分工。
- 2026-12-27 · [P11 企业检索接入核验](docs/SEARCH_PHASE_11.zh-CN.md) 增加通用 MCP 拒绝私有实验工具和定位提示无法作引文的回归。18 项测试通过。记录 Harness 1.0.7 连接器行为、空引文处理和私有工具接入条件。
- 2026-12-27 · [P10 补充回归](docs/SEARCH_PHASE_10.zh-CN.md#回归与发布条件) 修复长路径同名正文候选靠后、并列问句第二个对象落选。定向 50 项通过，九个测试文件 153 通过、12 项 Word 相关失败、1 跳过。
- 2026-12-27 · [P10 公盘自然问句检索](docs/SEARCH_PHASE_10.zh-CN.md) 整句无命中后按业务短语、项目和阶段补查。已知原问五次只读对照中两份目标均排前二。九个相关测试文件 150 通过、12 项 Word 相关失败、1 跳过。
- 2026-12-27 · [P9 知识编译断点恢复](docs/SEARCH_PHASE_09.zh-CN.md) 支持单写者合成回放存档、来源复核和撤权清理。41 项回归通过。54 份历史结果跨进程恢复，20 道题回读顺序与从头回放一致。
- 2026-12-26 · [P8 业务题源与检索对照](docs/SEARCH_PHASE_08.zh-CN.md) 在 20 道合成题中对照直查、编译与按文号补搜。编译组核心正确 15/17，严格引文通过 12/17。修正原型的正式术语匹配、截短疑问及跨句误关联。41 项测试通过。独立员工盲测待补题源。
- 2026-12-26 · [P7 知识编译与原件追溯](docs/SEARCH_PHASE_07.zh-CN.md) 为 DeepSeek 合成输出加入内存回放，核验术语、文号、来源换版与撤权。原型 32 项回归通过。三次回读在已知合成题中集齐原件的题数由 14/15 升至 15/15。真实问答、跨句关系与持久化待验。
- 2026-12-26 · 公盘普通查询在同一快照合并路径和授权正文，按已入选的原件定位页码。新增 3 项回归通过。八个相关测试文件共 117 通过、12 失败、1 跳过。旧版复现全部 12 项失败，待补齐 Word 解析环境。每个正式阶段单独记录。[P6 联合检索与 50 万路径压测](docs/SEARCH_PHASE_06.zh-CN.md)
- 2026-12-26 · 记录 [DeepSeek 知识编译和搜索验证](docs/SEARCH_ARCHITECTURE.zh-CN.md#知识编译与检索验证)。更新架构图的来源核验步骤。合成实验中，词法组答对 8/15 道可答题，加入别名和文件引用后答对 14/15 道。两组各正确拒答 9 道缺证题。混合术语表补测命中 6/6 份指定合成材料，9 条含候选问句中的 7 条扩词动作符合预期。真实业务效果及端到端延迟待验。
- 2026-12-26 · 补充企业入口会话隔离验收。共享 stdio 的合成实验复现了旧候选跨会话复用。临时会话检查通过工作区切换、同名会话重建和批读校验。桌面路由与模型目录等 16 项定向测试通过。真实账号下的文件撤权待验。[隔离验收](docs/SEARCH_ARCHITECTURE.zh-CN.md#合成材料联调)
- 2026-12-26 · 更新企业检索设计文档和逐次变更记录约定。DeepSeek 离线知识编译待实现。GPT-6 Luna 在线调查已通过有效原件与缺证两项合成联调。公盘沿用按需 PaddleOCR，两条模型输入链路均排除公盘 OCR 数据。企业桌面原件复开与撤权待验。[总图](README.zh-CN.md#企业检索架构) · [数据流](docs/SEARCH_ARCHITECTURE.zh-CN.md)

### Removed

- Docker assets removed: `Dockerfile`, `docker-compose.yml`, `.dockerignore`,
  and the `release.yml` Docker release workflow. The project runs via bare
  Python (`library serve`); server deployments are git-based.
- Desktop/Tauri application shell removed. The GUI is now browser-only
  (`frontend/`, a Vite dev server) and connects to a separately started
  backend (`library serve`). Windows/macOS/Linux desktop bundles, the
  packaged Python sidecar, and the NSIS/DMG/deb/rpm/AppImage packaging
  tooling are gone.

## 0.3.6 - 2026-08-20

### Changed

- Chat delivery is now durable: every public event is committed before SSE
  delivery, frames carry resumable cursors, GUI and CLI clients reconnect
  automatically, and explicit cancellation is independent from viewer
  disconnects.
- Tool calls expose replay-stable turn/index identifiers without leaking or
  replacing provider-side identifiers used for model tool-result pairing.
- Session and completed-task collection APIs support stable keyset pagination,
  backed by composite indexes that also keep bounded retention scans fast.
- Optional document, storage-byte, ingest-backlog, and concurrent-chat gates
  reject excess work with HTTP 429 before expensive processing begins.
- Relation mining, section embeddings, task cleanup, and event cleanup now
  have explicit read, candidate, page, batch, and retention bounds.
- PostgreSQL can run through transaction-pooled proxies with disabled asyncpg
  statement caching and globally unique prepared-statement names.
- Managed deployments can migrate once with `library-db-prepare`, disable
  runtime schema DDL on API/worker replicas, use `/live` for liveness and
  `/ready` for bounded database/storage readiness checks, and run queue-only
  workers without periodic scheduling.
- Prompt-cache reporting distinguishes whole-prompt coverage from eligible
  prefix reuse, and finalization keeps cache-affecting request parameters
  stable across execution rounds.

### Fixed

- Compatible-provider tool arguments receive bounded, semantics-safe JSON
  repair; ambiguous malformed calls are rejected and can be corrected up to
  two times instead of executing with invented values.
- Durable event replay waits for the persisted terminal event when conversation
  completion and event commits race, avoiding prematurely closed streams.
- Legacy CLI SSE streams without durable conversation identities still finish
  cleanly, while identified turns continue reconnecting until a terminal event.
- The Settings page no longer exposes or persists the bundled sidecar's
  ephemeral runtime port as a user-configured remote backend.

## 0.3.5 - 2026-08-19

### Changed

- Agent execution now has an explicit evidence-gathering checkpoint before
  final composition. Once research is closed, tools are disabled and the
  model receives up to two bounded attempts to return a complete answer.
- Source citations selected at the checkpoint are validated against successful
  `read_files` output. Entry IDs, exact visible quotes, and PDF page or PPTX
  slide positions must all be supported by evidence from the current turn.

### Fixed

- Final answers no longer lose article-source anchors when the model emits body
  markers without their definitions. The runtime assigns stable markers and
  appends verified definitions deterministically before display-link rewriting.
- Model-written definitions for assigned markers are replaced with the
  validated manifest, and missing body markers receive a compact source
  fallback so every verified citation remains reachable.

## 0.3.4 - 2026-08-19

### Changed

- Long text and Office documents now produce stable, named sections; oversized
  inputs are indexed in bounded concurrent chunks with file-level summaries,
  coverage metadata, and deterministic heuristic fallbacks.
- Citation links now retain complete source locators: PDF page plus verified
  quote, DOCX block plus quote, PPTX slide plus quote, and XLSX sheet plus
  cell or row plus quote. The viewer preserves and consumes every locator
  field together.
- Agent replay now validates stored tool history strictly, keeps provider
  prompt prefixes append-only, applies per-tool timeouts, canonicalizes tool
  schemas, and reports cache-eligible hit/reuse metrics in live and replay APIs.
- Agent tool fan-out now uses a bounded rolling pool, configurable with
  `AGENT_MAX_PARALLEL_TOOL_CALLS`, so one model response cannot open an
  unbounded number of database sessions or retain every tool result at once.
- Scanned-PDF visual question answering caps each read to five pages, sends at
  most three page images per provider request, enforces serialized payload and
  render-size budgets, and falls back to single-page calls when a model does
  not support multiple images.
- PDF, DOCX, and PPTX question reads now preserve readable source text before
  considering OCR or document vision. Visual inspection is reserved for
  requested ranges without readable text, while image reads fall back to their
  persisted descriptions when a live vision call fails.
- Embedding and rerank HTTP connections are reused within each event loop.
  Provider responses are validated for vector count/dimensions and usable
  rerank results before they enter the semantic index or ranking pipeline.
- Ingest task outcomes now report extraction, vision, intelligence, embedding,
  status-persistence, and total-pipeline stage durations. Throughput reporting
  distinguishes scheduled reprocessing from ordinary uploads without changing
  the underlying task kind.
- The provider diagnostics action now sends a real image to the vision profile
  and validates enabled embedding and rerank providers as well as chat models.
- Retrieval evaluation now includes a concurrent load runner with throughput,
  latency percentiles, quality metrics, and enforceable thresholds.
- Default task-worker and ingest-LLM concurrency are both four, while remaining
  independently configurable for workload and provider limits.
- LLM profiles now carry explicit dialect, context-window, tokenizer, vision,
  tool, temperature, and output-token-parameter capabilities. Token-aware
  request compaction keeps conversation history within the resolved model
  window without modifying stored turns.
- Prompt-cache metrics now include a configurable three-state SLO verdict:
  met, breached, or insufficient data.
- Whole-library semantic rebuilds page through database entries, and confident
  scoped section matches backfill locators for lexical recall candidates.
- Task deliveries now carry a unique owner token. Heartbeats, completion,
  retry, and stale-lease recovery use owner-and-lease compare-and-swap checks;
  loss of ownership cancels the old handler, and periodic ticks use time-slot
  dedup keys so every completed tick leaves a distinct successor.
- Worker retries use configurable bounded exponential backoff. Database
  bootstrap also collapses legacy duplicate active tasks before installing the
  active-dedup constraint, preserving the most executable delivery.
- Upload limits are enforced while multipart bytes stream through ASGI, before
  framework spooling. File bytes are counted exactly, non-file multipart data
  is bounded separately, and an obviously oversized `Content-Length` is
  rejected without consuming the body.
- Upload commit ambiguity is compensated safely: local partial files are
  removed, bounded S3 multipart writes abort on failure, object deletions are
  persisted as retryable tasks, and soft-deleted database rows are never
  reused as live content-addressed uploads.
- A duplicate upload now resumes failed ingest or schedules a per-file semantic
  refresh for ready content. Refreshes reuse vectors only when provider,
  model, dimensions, and section text hash all match the current index.
- PostgreSQL deployments serialize conflicting tool scopes and concurrent
  turns for one session with transaction advisory locks, while retaining the
  lightweight in-process locks used by SQLite.
- Late-page PDF visual reads render only the requested page range; image size,
  page count, serialized request size, and multi-image compatibility remain
  bounded independently.

### Fixed

- Settings connection probes use a small but provider-compatible output
  budget instead of a one-token cap rejected by some reasoning models.
- Answer-language instructions now stay anchored to the current user's
  original question even when retrieved evidence or runtime messages use a
  different language.
- Semantic indexing ignores generated placeholder-only section titles while
  preserving real OCR and text headings.
- Legacy databases with duplicate active task dedup keys upgrade without
  manual repair, and configurable retry delays remain capped even after many
  attempts.
- PPTX reads no longer discard earlier slide text merely because a later slide
  is empty, and empty vision-provider responses are surfaced as explicit
  errors instead of synthetic answer text.

## 0.3.3 - 2026-07-03

### Added

- Multimodal chat input: paste or drag images into the chat composer to ask
  about your library together with a picture. Images ride the current turn
  only (never re-sent in history, so token cost stays flat) and render in the
  transcript. `LIBRARY_CHAT_VISION` (auto|on|off, default auto) probes the
  chat model once per model and, for a text-only model, routes images through
  the `vision` profile as an injected description — automating the manual
  "describe the image first" workaround. Per-turn caps via
  `LIBRARY_CHAT_IMAGE_MAX_COUNT` / `LIBRARY_CHAT_IMAGE_MAX_BYTES`. Pasted
  images are persisted per turn and re-displayed as thumbnails when a session's
  transcript is reloaded (UI only — still never re-sent to the model).
- `POST /v1/settings/llm/test` probes each configured LLM profile with a tiny
  chat call (bounded by a timeout) so a mistyped key/base-URL/model is caught
  at config time; a "Test connection" button surfaces per-profile status. A
  settings PUT that first makes required profiles valid now auto-reprocesses
  ingests that failed before a key existed.
- `OCR_MAX_PAGES` (default 300) caps scanned-PDF OCR and records an
  `ocr_page_cap` partial-coverage reason when it trips.

### Changed

- Transient provider failures (rate limits, 5xx/529 overload, timeouts) are
  retried with bounded exponential backoff honoring `Retry-After`, so a brief
  overload no longer discards a whole agent turn's accumulated tool work.
- CPU-bound document parsing (PDF/DOCX/PPTX/spreadsheet) runs off the event
  loop, keeping the API responsive and worker heartbeats alive during large
  ingests.
- GUI search tokenizes multi-word queries and ranks results instead of
  matching one contiguous phrase; the per-hit related-entries walk is limited
  to the top hits so latency no longer scales with match count.
- Releases install from the locked requirements exported from `uv.lock`, so
  shipped versions match what CI tested; CI gained a `uv.lock` drift gate.

### Fixed

- Selective WebDAV publish no longer leaks the full folder/tag taxonomy or any
  sessions/conversations/journals — only the taxonomy and relations reachable
  from the selected entries ride along.
- Agent per-call token budgets are sized for reasoning models (plan 2048,
  execute 4096, vision-describe 4096), which spend most of their output budget
  on hidden reasoning before any visible text — the old smaller caps were
  consumed by reasoning and truncated the plan/answer/image description to
  empty ("can't read the image" even when the model and image were fine).
- The LLM test-connection probe treats a rate-limit (429) as reachable and no
  longer retry-storms it into a false timeout when several profiles share one
  provider account.

## 0.3.2 - 2026-07-03

Hardening release from a full code audit: fixes for data-loss, correctness,
and safety defects across WebDAV sync, the mirror vault, ingest pipelines,
semantic recall, the agent runtime, and the CLI/MCP surfaces.

### Fixed

- WebDAV pull no longer clobbers newer local edits, resurrects locally
  deleted entries, or wipes local-only tag assignments: a minimal conflict
  guard skips rows whose local `updated_at` is newer, preserves newer local
  deletions, and merges tags instead of replacing them.
- WebDAV pull re-downloads remotely-changed file content instead of marking
  the stale local bytes as hydrated, so `files.sha256` no longer diverges
  from the stored blob.
- WebDAV folder/catalog import handles children exported before their parent
  (no foreign-key crash), reconciles same-name folders across machines by
  `(parent_id, name)`, and rejects path-shaped remote ids/names.
- WebDAV publish records and checks a `library_id`, refusing to overwrite an
  unrelated remote library, and a full publish now reads-and-merges the remote
  snapshot instead of dropping remote-only entries.
- Mirror uploads into a folder (GUI `folder_id` style) now write the file into
  the folder's directory instead of the vault root, and disk/DB name-collision
  suffixes agree.
- Folder rename/move relocates the on-disk mirror directory; renaming or moving
  a not-yet-hydrated WebDAV entry no longer 500s; and folder relocation is
  crash/partial-failure tolerant and runs off the event loop.
- `scan`/`apply` correctly handles moves to the vault root and no longer
  mis-attributes a deleted duplicate's file to another entry.
- Ingest is more robust: archives containing dangling/absolute symlinks or an
  inner tar in a subdirectory no longer crash; decompression bombs are refused
  from the declared sizes before extraction; and text files in cp1252/latin-1
  and similar legacy encodings decode correctly instead of as UTF-16 mojibake.
- Semantic index refreshes are serialized within and across processes, use
  unique temp files, cap embedded text length, avoid wiping a populated index
  on an empty entry set, avoid re-embedding the whole library on the first
  per-file refresh, and recover from a stale sqlite-vec sidecar.
- Agent runtime: bounded resume-history replay, a terminal branch for
  filtered/refused responses (no more burning the round budget), off-loop PDF
  quote location, escaped citation link text, and DSML text tool-call parsing
  gated to the providers that actually use it.
- Metadata search rescues short non-CJK terms (`AI`, `Go`), escapes `%`/`_`
  wildcards, and keeps short CJK terms in ranking; Postgres CJK search routes
  through ILIKE.
- CLI/MCP: SSE indentation is preserved in streamed answers; the MCP stdio
  server dispatches requests concurrently, ignores unknown notifications, and
  drains in-flight work on EOF; `/ls` lists entries; Ctrl-C during a chat turn
  cancels the turn instead of quitting; errors surface when the spinner is
  disabled; and `~` is expanded in upload paths.
- Security hardening: `LocalStorage` refuses path-escaping keys; LLM-supplied
  regexes in `query_log`/`analyze_container` run in a killable subprocess with
  a wall-clock timeout; folder-download zip members are sanitized against
  zip-slip; WebDAV routes no longer echo raw internal errors; and the server
  logs a warning when bound to a non-loopback host without a token.
- Alembic `upgrade head` succeeds on PostgreSQL when revision ids exceed 32
  characters; interrupted SQLite table rebuilds are recovered on next start;
  and the pooled connection is no longer left with foreign keys disabled.

### Added

- `LIBRARY_UPLOAD_MAX_BYTES` caps `POST /v1/upload` (default `0` =
  unlimited); oversized uploads are rejected with 413 before the body is
  spooled to disk.

### Changed

- `glowpy` is pinned to an exact commit instead of a moving branch.
- The unused `cost_estimate` / `total_cost_estimate` fields now surface as
  `null` rather than a misleading constant `0`.

## 0.3.1 - 2026-07-02

### Added

- Added provider call TPS limiting for LLM, embedding, and rerank requests,
  with runtime settings overlay support.
- DOCX and PPTX embedded images can now be described by the vision profile,
  queried with `read_files(question=...)`, and persisted for fallback reads.

### Changed

- PDF, PPTX, and DOCX image descriptions are inserted back into native document
  positions before indexing: PDF figures per page, PPTX images per slide, and
  DOCX images near their source block.
- Embedding request batch size is capped at 10 for the GUI and backend
  settings.

### Fixed

- Text-layer PDF readback now includes persisted figure descriptions for
  targeted page reads and pattern searches.
- Existing invalid overlay values such as `embedding_batch_size > 10` are
  ignored instead of overriding safe defaults.

## 0.3.0 - 2026-07-01

### Added

- WebDAV knowledge-pack sync can publish and consume snapshots without
  syncing the live `LIBRARY_HOME` directory.

### Fixed

- Follow-up chat turns now give the planner lightweight same-session context,
  so terse requests like "continue" or "expand that" stay on the prior topic
  instead of being mistaken for standalone small talk.
- EPUB citation links now carry quote locators and the EPUB viewer searches
  the spine to jump to the cited passage.
- WebDAV JSONL metadata parsing now preserves Unicode line separators inside
  JSON strings and reports the affected metadata file and line on parse errors.
- WebDAV download sync now reuses existing local tags with the same name and
  facet, including case-only variants such as `FAQ`/`faq`, avoiding
  `tags(name, facet)` uniqueness failures when importing a remote snapshot.
- WebDAV metadata import now writes `summarized_journal_ids` as SQL NULL for
  `reflect_turn` journal rows, avoiding the journal integrity check failure
  exposed by existing remote snapshots.
- The WebDAV download sync dialog now uses a download icon instead of matching
  the upload sync icon.

## 0.2.11 - 2026-06-30

### Fixed

- Backend logs now include startup milestones, request failures, slow
  requests, upload diagnostics, and task runner lifecycle events.

## 0.2.10 - 2026-06-26

### Fixed

- `read_files` deep reads now reopen original files or complete extracted
  text instead of ingest/index previews, with consistent heading, page, line,
  pattern, and offset behavior across EPUB, PDF, Office, email, and archive
  members.
- Office previews now surface a timeout error if the embedded viewer never
  finishes initializing.
- Added regression coverage for continuing a loaded historical session with
  prior turns replayed into the execute phase.

## 0.2.9 - 2026-06-25

### Fixed

- EPUB previews now open API-served original files reliably and expose
  Office-style current-page / total-page navigation.
- SQLite startup bootstrap now runs post-baseline shims in separate
  transactions, allowing existing user libraries with live `file_entries`
  foreign keys to migrate the expanded file-kind check constraint.

## 0.2.8 - 2026-06-24

### Changed

- Headroom-based read compression is now the standard path for long text,
  logs, archive members, PDFs, and read-files tool output.
- The Headroom compression core is vendored so packaged builds no longer
  depend on the external Headroom package or its optional ONNX stack.

### Fixed

- Session replay handles stopped/error turns more reliably.
- PDF inline content responses now support byte ranges for better large-file
  viewer performance.

## 0.2.7 - 2026-06-19

### Added

- Bundled agent skills now include `allowed-tools` / `compatibility` metadata
  and one-shot CLI command references for agents that do not enter the REPL.

### Changed

- `/v1/discover` is now a pure read path by default; seed-scoped relation
  vetting runs only when explicitly requested via `vet=true` / `--vet` and is
  scheduled in the background.
- Task runner settings are refreshed dynamically so runtime configuration
  updates are picked up without restarting long-lived workers.

### Fixed

- Empty agent execute responses after planning now surface as explicit errors
  instead of silent zero-token answers.
- Closed chat sessions can be reopened by sending another message, so users can
  continue the same conversation after restarting the app or computer.
- Interrupted or overlong chat turns are finalized server-side and replay as
  stopped/error turns instead of leaving the GUI transcript spinning forever.
- Resumed tool results use the expected message roles.
- Duplicate ingest tag attachments are de-duplicated before insert, avoiding
  `entry_tags(entry_id, tag_id)` uniqueness failures.
- Files are now marked `failed` whenever their `ingest_file` task reaches
  terminal `dead`, including stale-task recovery and no-LLM startup sweeps.
  A bootstrap repair also reconciles older databases where files were left in
  `processing` after dead ingest tasks.
- Discover relation vetting skips detail queries when there are no candidates.

### Documentation

- Documented PDF and image indexing budgets, chunking behavior, OCR caps,
  embedded PDF image caption limits, standalone image ingest limits, and PDF
  read-time windows in English and Chinese usage docs.

## 0.2.6 - 2026-06-19

### Added

- `library mcp` now follows CLI backend discovery and exposes structured
  workflow tools for asking Library, upload, download, export, search, and
  metadata reads.

### Changed

- SVG files now route through the text/XML pipeline instead of the raster image
  pipeline, avoiding native rasterization dependencies while preserving
  searchable SVG structure and labels.

## 0.2.5 - 2026-06-18

### Added

- Chinese and English GUI tutorials for non-technical users, linked from both
  README files.
- Settings-page first-run status that explains missing LLM profile
  configuration before users import files or ask questions.
- Upload dialog, Help, and tutorials now remind users to watch Activity or
  Library status until AI file analysis finishes.

### Changed

- Chat now checks required LLM profile configuration before sending a turn and
  surfaces a clearer setup message when model credentials are missing.

### Fixed

- Ollama OpenAI-compatible profiles now use the legacy `max_tokens` chat
  parameter and avoid unsupported thinking controls during ingest.

## 0.2.4 - 2026-06-11

### Fixed

- Citation footnotes now show the cited quote excerpt while hiding internal
  `quote_status=...` markers; source links and quote/page locators are still
  preserved.

### Changed

- Switched `py7zz` back to the upstream PyPI package at `>=1.3.1`, replacing
  the temporary forked wheel URLs now that upstream publishes ARM64 wheels.

### Release Notes

- Stable release for the 0.2.4 line, including the 0.2.4-rc.1 feature set.

## 0.2.4-rc.1 - 2026-06-10

### Added

- Optional API bearer authentication via `LIBRARY_API_TOKEN`, with CLI and
  GUI client support for sending the token.
- Auto chat mode now defaults new turns to planner-selected quick/standard/deep
  execution budgets, with visible budget upgrade notices when fresh evidence
  justifies continuing.
- `library eval ablation-run` for candidate-pool component attribution
  across metadata, relation expansion, semantic recall, rerank, and full
  recall configurations.
- `library mcp` / `library-mcp` stdio server exposing the read-only
  retrieval tool set to MCP-capable clients.
- Python linting baseline with `ruff check src tests` in CI.
- Postgres metadata search now uses native text-search expressions with GIN
  indexes, and eval coverage now includes a tiny CJK short-term dataset path.
- Journal recall now annotates stale entry references caused by deletion or
  reprocessing, downgrades stale notes behind current notes, and hides rows
  invalidated by later contradictory reflections.
- `MAINTENANCE_DAILY_TOKEN_BUDGET` can cap rolling 24-hour background
  maintenance LLM usage and defer low-priority speculative tasks when spent.
- Relation discovery now vets directly hit unjudged edges lazily during
  `/discover`; periodic batch `vet_relations` is opt-in via
  `RELATION_BACKGROUND_VETTING_ENABLED`.
- Citation display now marks quote-bearing footnotes as
  `quote_status=verified` or `quote_status=unverified` after checking the
  cited entry's original readable text with whitespace/punctuation
  normalization.

### Changed

- Split the eval implementation into dataset, retrieval, metrics, reporting,
  prompt, and probe modules while keeping `library.eval.core` as the
  compatibility import path.

### Fixed

- `query_sql` now disables DuckDB external access before executing
  model-authored SQL, blocking path-literal, scan-function, and glob-style
  local file reads outside the loaded entries.
- E2E test temp directories are cleaned with a retrying Windows-aware helper.
- OCR PDF VLM readback no longer counts PDF pages synchronously on the async
  read path.
- Mixed metadata queries keep short CJK terms via LIKE fallback instead of
  silently dropping them from trigram FTS.

### Documentation

- Documented API token use, compose localhost binding, and the known risk of
  syncing a live `LIBRARY_HOME` with file replication tools.

## 0.2.3 - 2026-06-05

### Added

- CLI chat mode control: `/mode [quick|deep]` now shows or switches the
  investigation mode, and CLI chat requests send the selected mode to
  `/v1/chat`.
- `library init` now includes optional embedding, semantic recall, rerank,
  and evidence-selection settings in the generated starter `.env`.

### Fixed

- Session list and transcript APIs now expose the latest recorded chat mode so
  the UI can replay sessions without silently falling back to deep mode.
- Final-answer continuation and Quick-mode forced-answer guardrails now ask
  the model to keep the same language as the user's latest message.
- `recall_knowledge` now prioritizes selected evidence entries before journal
  note-linked entries when building `candidate_entry_ids`, so rerank/quota
  evidence selection is preserved for follow-up verification and reads.

### Changed

- Clarified internal `search_metadata` naming so local metadata signal ranking
  is not confused with the optional external reranker.
- GitHub release notes now pull the matching version section from
  `CHANGELOG.md`, keeping generated release notes aligned with prior releases.

### Validation

- Added coverage for CLI quick/deep mode requests, starter `.env` retrieval
  settings, session mode restore, and selected-evidence candidate ordering.
- Main CI passed for the post-0.2.2 fixes before preparing this release.

## 0.2.2 - 2026-06-04

### Added

- Settings UI and API controls for embedding, semantic recall, rerank, and
  evidence-selection configuration.

### Fixed

- Citation footnotes now hide raw `entry_id`, `quote`, and `reason` metadata
  in more model output variants, including quoted `entry_id` values and fields
  emitted in a different order.
- OpenAI-compatible chat adapters now convert DeepSeek-style DSML text tool
  calls into real tool calls instead of leaking pseudo-XML into the answer.
- Quick mode now performs a forced final-answer retry when the capped final
  turn still tries to call a tool, reducing "no final answer" failures.

## 0.2.1 - 2026-06-03

### Added

- Chat UI **Quick / Deep** mode switch.
- Request-level chat mode API: `POST /v1/chat/{session_id}` now accepts
  `mode: "quick" | "deep"`.
- Deterministic, non-LLM `read_files` result compression for long Agent reads.
  Large text, PDF text, JSON, log, and code-like results can now be trimmed
  before entering the chat model while preserving page/line/offset reopen
  anchors.
- `read_files` now accepts `compress: false` for exact reopen reads of omitted
  ranges.
- Runtime settings for read result compression, including a Settings-page
  toggle and `.env` defaults via `READ_COMPRESSION_*`.
- Broader text-pipeline routing for common code/config/data extensions such as
  `.json`, `.yaml`, `.toml`, `.xml`, `.html`, `.csv`, `.py`, `.js`, `.ts`,
  `.go`, `.rs`, `.java`, `.sql`, and shell scripts.

### Changed

- Quick mode keeps the plan phase but caps execute to three LLM calls: the
  first two may gather evidence with tools, while the third disables tools and
  must answer from collected evidence. Deep mode keeps the existing full ReAct
  investigation budget.
- Documentation now describes the quick lookup path separately from the full
  deep investigation workflow.
- Agent instructions now treat compressed `read_files` output as lossy:
  visible text remains quoteable, but omitted markers must be reopened before
  quoting or relying on omitted evidence.

### Validation

- Added unit coverage for PDF page, text, JSON, log, and code read compression.
- Added `read_files` e2e coverage for compressed reads and `compress: false`
  reopen behavior.

## 0.2.0 - 2026-05-30

Library 0.2.0 moves the project toward a personal-library research agent:
retrieval remains local-first and source-grounded, while optional semantic
recall, reranking, and evaluation commands make report-generation quality
measurable.

### Added

- Optional semantic recall using OpenAI-compatible embeddings, with
  DashScope/Bailian `text-embedding-v4` as the documented default.
- Optional `sqlite-vec` semantic-index backend, with file-index fallback.
- Optional second-stage reranking with separate `RERANK_*` credentials.
- Hybrid `recall_knowledge` evaluation support with batched recall, answer
  probes, answer-run aggregates, and report comparison.
- `library eval compare-report`, which compares one-shot RAG reports with
  the full ReAct investigation workflow using blind pairwise judging.
- BEIR-style dataset import that runs ingest synchronously and supports
  resumed/concurrent imports.
- Entry metadata FTS expansion for richer lexical recall.

### Changed

- Semantic recall and rerank are opt-in; no chat, vision, or ingest API key is
  reused implicitly for embedding or reranking.
- `recall_knowledge` can merge lexical and semantic candidates, apply RRF-style
  scoring, optionally rerank, and select evidence with source quotas.
- Evaluation reports distinguish candidate-pool retrieval metrics from
  final-answer/report metrics.

### Validation

- SciFact 300 retrieval with rerank top-80 reached MRR 0.7226, hit@10 0.8800,
  and hit@100 0.9133 in local validation.
- SciFact 300 bounded answer-run with rerank top-80 and quota reached evidence
  hit 0.8667, citation hit 0.7133, and label accuracy 0.8085.
- A 30-query end-to-end report comparison favored the ReAct workflow over
  one-shot RAG in 26/30 cases, with 2 one-shot RAG wins, 2 ties, and 1 timeout.

### Notes

- ReAct report generation improves report quality at substantially higher
  latency and token cost. It is best treated as a deep investigation mode, not
  as the default path for every quick lookup.
- Some OpenAI-compatible models may occasionally emit invalid JSON tool
  arguments; the runtime tolerates these failures, but they can waste tool
  turns and should be improved in later releases.
