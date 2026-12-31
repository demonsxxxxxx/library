# P25 · Library 总架构与对外工具清单

2026-12-29 · 55 试点 c541986 · 本地 f043dbe 及 P17–P24 工作树 · [架构与阶段索引](SEARCH_ARCHITECTURE.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

本页记录 P25 的接口与实验。跨文档知识编译已暂停。后续编译范围、单页工具和私有搜索返回字段见 [P26 路径与单文档编译](SEARCH_PHASE_26.zh-CN.md) · [P30 公盘 PDF 单页回读](SEARCH_PHASE_30.zh-CN.md) · [P33 路径与正文候选](SEARCH_PHASE_33.zh-CN.md)。

**接入方先按资料来源选择入口。** 上传库可直接查候选、读文件，也可将整道题交给 Library。公盘试点面向所有者提供定位结果。公盘 Agent 试验通过独立会话的两项工具搜索和回读，交付前由宿主核验引用。该连接已做隔离验证，正式部署待验。

| 调用方需要什么 | 对应入口 | 结果与范围 |
| --- | --- | --- |
| 找已入库的文件 | `search_files` 或 `GET /v1/search` | 按元数据等信号匹配，返回目录项 ID 和文件信息 |
| 外部 Agent 自己调查上传库 | `recall_knowledge` → `read_entries_metadata` → `read_files` | 候选 → 选读位置 → 原文。按缺口追加检索 |
| 直接取得 Library 的回答 | `ask_library` 或会话与聊天 API | Library Python Agent 使用自己的模型配置，返回回答和会话标识 |
| 所有者在 55 查公盘 | `POST /v1/share-index/search` | 相对路径、大小或物理页提示。按当前 SMB 权限打开原件 |
| Agent 在公盘内调查 | `share_search` → `share_read` → 宿主核验 | 私有会话实验。仅回读获准的原生 DOCX 归档片段，PDF 只作定位 |

## 一、数据从哪里来

实线表示已有数据路径。虚线表示独立验证、试验或待部署的连接。图中数据库对应 55 单所有者试点。

```mermaid
flowchart TB
    Client["业务调用方 · Web / CLI / Agent"] --> Main["主 API · 上传库"]
    Owner["所有者 · 公盘查询"] --> Search["私有搜索 · 路径与正文"]
    Ext["外部 Agent · 独立调查会话"] -.-> Tools["share_search / share_read"]
    Tools -.->|"搜索"| Search
    Main --> Store[("原件与解析修订 · mirror 存储")]
    Main --> PG[("PostgreSQL 17 · 目录项、标签、任务、会话")]
    Store --> Parse["上传解析 · DocReader 与格式专用管道"]
    Parse --> PG
    Parse --> Store
    Main -->|"直接检索"| Recall["元数据、笔记、关系召回"]
    Main -->|"委托问答"| Agent["Python Agent · Library 聊天配置"]
    Agent --> Recall
    PG --> Recall
    Recall --> Read["按 entry_id 和位置回读"]
    Store --> Read
    Read --> Cite["核对原文、来源修订和位置"]
    SMB["只读 SMB 公盘"] --> Broker["Broker · AD 授权和目录限制"]
    Broker --> Inv["增量清单 · 文件版本和路径"]
    Inv --> DB[("所有者 SQLite · 清单、授权、正文、FTS5")]
    Broker --> Extract["计划内 PDF / DOCX · DocReader"]
    Extract --> DB
    Extract --> OCR["解析时按需 PaddleOCR"]
    OCR --> DB
    DB --> Search
    Search --> Locate["相对路径、大小、物理页提示"]
    Locate -.-> Bound["已授权候选 · 绑定修订和会话"]
    DB -.-> Bound
    Bound -.-> Native["原生 Word 片段 · 证据 ID 与字符区间"]
    Native -.-> Guard["交付前重新批读和逐字核验"]
    DB -.->|"独立核对来源与片段授权"| Compile["独立实验 · DeepSeek 离线编译"]
    Compile -.-> Wiki["别名、文号、主题页与原文关联"]
    Wiki -.->|"导航与补搜"| Search
```

### 55 的部署与存储

| 部件 | 职责 | 现场状态 |
| --- | --- | --- |
| Web 网关 | 前端静态资源和 API 分流。公盘走专用 Unix socket，普通 API 走主应用 | 8091 试点运行中 |
| 主 API 和后台任务 | 文件上传、目录、任务、搜索、会话、引用、导出。处理入库和调查后任务 | Worker 开启，周期任务调度关闭。公盘目录同步由私有进程管理 |
| 主库与文件存储 | 文件身份和目录项分别管理。数据库记录结构、关系与任务，存储层保管文件字节和解析产物 | PostgreSQL 17.11，存储后端 mirror。单机版另支持 SQLite，远端部署可选 S3 |
| 公盘 Broker | 在批准目录内代理 SMB 只读访问，衔接 AD 授权、扫描和计划内原件读取 | 独立进程，源文件保留在公盘 |
| 私有索引 | 清单分批刷新，按路径绑定大小、修改时间、摘要和解析修订。同内容可共用归档正文，每条路径独立核验 | 独立 SQLite，FTS5 trigram，启用所有者限制、内存保护、正文计划及 OCR 队列 |

公盘状态接口返回的最近成功时间为北京时间 2026-12-29 10:05:58。100,238 条文件路径中，42,142 条具有就绪正文，去重后有 31,123 份正文。其余路径包含计划外文件及解析受限文件。就绪表示有可搜索文字，具体页和表格的完整性须回读核对。[试点发布](SEARCH_PHASE_13.zh-CN.md) · [网关分流](../scripts/deploy/private/nginx.conf#L25) · [存储分工](SEARCH_PHASE_12.zh-CN.md) · [正文索引](../src/library/share_index/content.py)

### 解析、检索与引用

- **上传库**。PDF、Word 使用固定版本 WeKnora DocReader v0.9.1。其他格式按注册管道处理，包括文本文档、表格、演示稿、邮件、日志和压缩包。上传修订可保留正文、表格、图片、位置和覆盖信息。文件夹、分类目录、标签、保存视图、笔记和关系为检索提供入口。[文档解析](WEKNORA_INGEST.md) · [格式注册](../src/library/pipelines/registry.py) · [存储设计](../DESIGN.md#where-a-document-goes)
- **上传库召回**。普通文件搜索使用元数据等信号。综合召回合并笔记、标签和目录项，按 RRF 等信号排序并选取候选。55 的 Word / PDF 修订正文召回、文档搜索试点、向量召回和重排开关均关闭。已经定位到文件时可按格式回读内容。[直接搜索](../src/library/services/user_files.py#L97) · [综合召回](../src/library/agent/tools/recall_knowledge.py#L108)
- **公盘解析**。先收集路径，计划内符合条件的 PDF 和 DOCX 才进入正文队列。当前清单模式的选择条件包括非空、单份至多 16 MiB、跳过临时和搁置目录等。PDF 按物理页归档，解析阶段可异步补识别。搜索复用已有文字和页标。公盘 OCR 及无法区分来源的混合补文限私有定位。扫描页、图表和版式证据的原页视觉回读待接入。[选择规则](../src/library/share_index/connector.py#L52) · [OCR 分工](SEARCH_PHASE_19.zh-CN.md)
- **公盘问句**。55 先直查整句，空结果再提取短语，按明确项目或阶段缩小范围。路径匹配用于初筛和交付，正文匹配查已归档的三字以上短语。普通合并窗口最多 25 条。正文限额前关联当前发布清单、计划、活动授权和匹配修订。本地 P14 增加显式范围前置、页内定位和标题优先等处理。[本地搜索](../src/library/share_index/catalogue.py#L66) · [正文关联](../src/library/share_index/body.py#L435) · [版本差异](SEARCH_PHASE_14.zh-CN.md)
- **业务版本**。按问题确认主体、地区、阶段、用途、时间和生效状态。路径、文件名、修改时间和标题中的 final 只作选读提示。多份候选冲突时保留各自出处。上传库可核对解析修订、原文位置及数值证据，公盘试验在交付前复验已读窗口。[验收口径](SEARCH_ACCEPTANCE.md) · [上传库引用校验](../src/library/agent/citation_manifest.py)
- **独立来源工具**。`source_catalog` 使用当前操作系统身份，在单独状态目录内提供扫描、登记、阶段及项目筛选、草稿查找、正文搜索和表单核对。其来源清单与上传库的分类目录是两个概念。[命令入口](../src/library/source_catalog/__main__.py) · [项目表单试点](PROJECT_FORM_PILOT.md)

## 二、Agent 能发现哪些工具

| 入口 | 工具数 | 适用范围 |
| --- | ---: | --- |
| 上传库 HTTP 工具接口 | 10 | 55 主 API 鉴权后实测 HTTP 200。按白名单分发只读工具 |
| 通用 stdio MCP | 17 | 同一组 10 项加下文的 7 项工作流。55 镜像注册表与本地 tools/list 一致 |
| Library 内置 Python Agent | 15 | 同一组 10 项加 5 项内部工具。按运行模式和模型能力使用 |
| 所有者专用 MCP | 2 | P22 至 P24 独立会话。55 当前镜像提供公盘位置查询，私有 MCP 接入待发布 |

通用 stdio 入口为 `library mcp` 或 `library-mcp`。HTTP 通过 `GET /v1/mcp/tools` 查询工具定义，通过 `POST /v1/mcp/tools/{name}/call` 传入 `arguments`。stdio 客户端可连接现有后端或使用嵌入式后端。主 API 的认证和所有者私有索引的来源、授权检查分别执行。[注册表](../src/library/mcp_server.py#L218) · [HTTP 分发](../src/library/api/routes_mcp.py#L17) · [内置注册](../src/library/agent/tools/__init__.py)

### 上传库只读工具（10 项）

| 工具名 | 关键入参 | 返回或使用场景 |
| --- | --- | --- |
| `recall_knowledge` | text、tags、limit | 跨材料召回。返回候选、扩展和待验证的 entry ID、线索和排序记录。text 可为单串或 OR 词组，最多 100 项 |
| `read_entries_metadata` | entry_ids、related_limit | 批量核对最多 50 条目录项的摘要、标签、分类、关联和可用定位信息 |
| `read_files` | requests，每项给 entry_id 和 reads | 按格式读页、段落、章节、行、表格或压缩包成员。每批最多 10 个请求，可按范围续查 |
| `search_metadata` | text、tags_all/any/none、folder_id、catalog_id、view_id、kind、lifecycle | 按目录、标签、文种和生命周期过滤候选，支持分页 |
| `search_journal` | text、tags、entry_id、since_days | 查既往调查笔记，默认排除失效或已被替代的记录 |
| `list_folder` | parent_id 或 path | 列实际文件夹的直接子目录和文件条目，省略两者时查根目录 |
| `list_catalogs` | parent_id、limit、offset | 浏览分类目录树，返回分类摘要和文档数 |
| `read_catalog` | id | 查分类节点、子分类和直接归类的样本文档 |
| `resolve_tag` | name、facet | 把已有标签名解析为可供精确过滤的标签 ID |
| `materialize_view` | id、limit、offset | 运行已保存视图的筛选规则，返回当前匹配条目 |

上传库使用 `entry_id` 选读文件。PDF 物理页和印刷页标签分别对应 `page_start` 与 `page_label`。某些 `read_files` 参数会请求视觉模型，依赖文件类型、配置和授权。`cursor` 续读依赖原始 Agent 回合，普通无状态 MCP 调用可显式指定读取范围。[参数与回读](../src/library/agent/tools/read_files.py#L76) · [每次调用的上下文](../src/library/mcp_server.py#L639)

### 通用 stdio 增加的工作流（7 项）

| 工具名 | 关键入参 | 行为与副作用 |
| --- | --- | --- |
| `search_files` | query、limit | 调用上传库 /v1/search，默认 25 条，最多 100 条 |
| `get_file_metadata` | entry_id | 返回一份文件的用户可见属性 |
| `ask_library` | query、mode、session_id、close_session | 创建或复用会话，运行内置问答。支持 auto、quick、deep，返回回答、计划、会话及对话 ID 等 |
| `upload_file` | local_path、remote_path 或 folder_id | 从 MCP 进程所在主机读本地文件并写入上传库。两种目标参数选一 |
| `download_file` | entry_id、destination_path | 将原件写入 MCP 进程所在主机的指定文件 |
| `download_folder` | folder_id、destination_path | 将文件夹 ZIP 写入指定文件 |
| `export_conversation` | destination_path、conversation_id、format | 导出 Markdown 或 ZIP，省略 ID 时选择最近完成的对话 |

上传、下载和导出涉及读写本地路径。下载与导出按二进制写入目标文件，同名目标可能被覆盖。独立检索会话仅需获准的检索与回读操作。[工作流实现](../src/library/mcp_server.py#L545) · [写入行为](../src/library/mcp_server.py#L389)

### 仅供内置 Python Agent 使用的工具（5 项）

| 工具名 | 职责 |
| --- | --- |
| `analyze_container` | 检查容器或压缩包成员 |
| `query_log` | 在已选日志文件内筛选和分析记录 |
| `query_sql` | 对指定的结构化文件执行受限 DuckDB 查询 |
| `generate_chart` | 根据数据生成图表附件 |
| `finish_research` | 结束调查，声明证据状态、引用和需核实的数字，进入回答阶段 |

### 公盘 Agent 工具（2 项，独立会话）

| 工具名 | 关键入参 | 返回和约束 |
| --- | --- | --- |
| `share_search` | query，补搜可加 terms | 首轮传完整原问，补搜保留原问并追加 1–3 个长度 3–80 的正文短语。返回会话候选 id、title、hint、readable 及 window_full。每轮最多 25 条，底层窗口满时可能仍有遗漏 |
| `share_read` | ids，可加 term、start | 每批 1–3 个本会话可读 ID。单份最多 1,600 个字符，含命中前最多 320 个字符。返回 text、evidence_id、start、end、next_start 和 next_match 等 |

公盘 HTTP 返回的相对路径由所有者用于复开。私有 Agent 只能提交本会话签发的候选 ID。选读结果限计划内、当前有效、允许交付的原生 Word 窗口。验证只拿已成功回读的证据 ID 与逐字引文。宿主的 `verify` 属于交付检查，终端工具列表只展示搜索和回读。[定义](../tools/share_agent.py#L26) · [服务端核验](../tools/share_agent.py#L326) · [宿主复验](../tools/share_agent_host.mjs#L95)

现有工具能定位已发布的归档版本。任一相关授权、内容、计划或修订变化时需要重新检索。试验按连接的 SQLite data_version 判定变化，其他索引写入也可能使旧 ID 失效。宿主重复调用原批读来核对引文窗口，单独一次复验通过仅说明该段存在。原件实时复开、表头与数据行对应关系及版本效力分别验收。[P22](SEARCH_PHASE_22.zh-CN.md) · [P23](SEARCH_PHASE_23.zh-CN.md) · [P24](SEARCH_PHASE_24.zh-CN.md)

## 三、知识编译和模型分工

| 模块 | 输入、职责与产物 | 交付状态 |
| --- | --- | --- |
| DocReader 与 PaddleOCR | 解析正文、图片和位置。OCR 仅在解析归档阶段按需运行，查询时复用索引 | 55 已启用 DocReader 和公盘 OCR 队列 |
| 上传库的后台任务 | 整理分类、标签、摘要、视图和文档关系，沉淀调查笔记，按任务配置调用模型 | 主库的既有能力，维护可通过任务接口触发 |
| 所有者公盘直查 | 项目和阶段规则、文件路径、全文索引与页标 | 55 运行，检索阶段依赖本地规则和索引 |
| 外部 Agent | 宿主环境的在线模型决定检索词、选读、补搜和回答。Library 分发工具并检查证据 | 试验中已核对工具调用和引文复验，真实业务自主调查待验 |
| 内置 Python Agent | 使用 Library 聊天配置，按问题规划、执行工具并流式返回回答 | 上传库现有入口，可从 ask_library 调用 |
| DeepSeek 离线编译 | 目标按当前授权和修订选择片段，提取有原句支撑的术语、文号、关联与主题线索 | 知识任务表及关联表在合成库验证，另有获准 Word 小样实验 |
| WeKnora Wiki 与 RAGFlow Tree | 分别验证主题合并、来源归因与事实抽取。处理换版、冲突和撤权时需重新检查有效来源 | 独立实验。WeKnora 已验证原生写页，换版后仍观察到旧块引用。Tree 做过模板级对照 |
| SAG-Wiki | 独立检索对照，测试快搜重排和按证据分支补搜。独立决策实验使用 GPT-6 Luna | 真实快搜与合成深搜回放。标准检索入口和工具清单见上节 |

**知识页负责导航，事实引用回到原件。** 全量目标是当前账号可见的文件清单及符合条件的正文。选择性深编译需要跟随输入指纹、修订、授权及规则版本增量更新。检索时对换版、撤回和冲突的线索重新查验，材料缺失时列出缺口。员工开放前需完成调用账号对应的文件可见性与撤权验证。[知识表](SEARCH_PHASE_12.zh-CN.md) · [编译器输入条件](../src/library/share_index/knowledge_clues.py#L40) · [同源对照](SEARCH_PHASE_18.zh-CN.md) · [原生 Wiki 换版](SEARCH_PHASE_21.zh-CN.md)

## 四、调用示例和其他入口

### 上传库自行调查

调用者先向 `GET /v1/mcp/tools` 查询定义，再向 `POST /v1/mcp/tools/recall_knowledge/call` 提交参数。HTTP 请求由宿主按已有后端配置鉴权。下例为合成请求，后续 ID 来自上一步响应。

```json
{"arguments":{"text":["交付验收","费用结算"],"limit":10}}
```

核对目录项后向 `POST /v1/mcp/tools/read_files/call` 提交读取范围。返回的 MCP 内容块由调用方检查 `isError` 后解析，并核对每个读取结果。

```json
{"arguments":{"requests":[{"entry_id":"<已选目录项 ID>","reads":[{"offset":0,"max_chars":1600}]}]}}
```

### 公盘直接查询与私有工具

所有者 HTTP 请求 `POST /v1/share-index/search` 仅接受字段 `query`，去除首尾空白后长度为 1–160。目录检索和正文短语的语法分别为常规文本、`::正文短语` 和 `路径片段::正文短语`。授权、公盘来源标识与 Origin 由宿主提供。[调用校验](../src/library/api/routes_share_index.py#L118) · [请求结构](../src/library/api/routes_share_index.py#L294)

私有 MCP 通过 `tools/call` 传递工具名和参数。示例按首次搜索、缺证补搜、回读排列。每次只发送当前步骤，补搜词由 Agent 在调查过程中选择。

```json
[
  {"name":"share_search","arguments":{"query":"这次项目交付实际花费了多少钱？"}},
  {"name":"share_search","arguments":{"query":"这次项目交付实际花费了多少钱？","terms":["交付记录"]}},
  {"name":"share_read","arguments":{"ids":["<本会话可读候选 ID>"],"term":"金额"}}
]
```

当连接命名为 library 时，宿主看到 `mcp__library__share_search`、`mcp__library__share_read`。每次调查使用独立作用域，关闭时释放候选和证据。返回 `source_changed` 时重新查询。源路径、客户端身份、任意文件读权限均由受信宿主管理。[私有会话](../tools/share_agent.py#L382) · [工具宿主](../tools/share_agent_host.mjs#L24)

### 命令行与运维

- **CLI**。运行 `library` 进入交互模式。单次命令包括 ask、chat、search、info、discover、ls、tree、upload、download、ingest、reprocess、export、check 和 tend。init、serve、mcp、eval 和 storage 分别用于初始化、后端、工具服务、评测与存储管理。[CLI 分发](../src/library/cli/repl.py#L504) · [单次调用](../src/library/cli/oneshot.py#L37)
- **技能说明**。仓库提供 ingest-vault、research-with-library、discover-and-curate 三组 CLI 使用说明，供外部 Agent 组织批量入库、调查导出与关系探索。[技能目录](../skills/README.md)
- **任务和同步**。主库有任务状态、手动维护、索引重建、设置、统计和 WebDAV 同步操作。公盘授权、同步、暂停、撤销和清除索引属于所有者管理操作。公盘原件复开依赖实际 SMB 授权。[维护任务](../src/library/api/routes_tend.py) · [私有索引](SHARE-INDEX.md)

## 五、核验依据与 HTTP 全表

本次对照本地运行时注册表、55 容器内入口及 HTTP 返回值。55 主 API 的工具目录与私有服务状态接口均返回 200。主 API OpenAPI 声明 74 条路径，按 HTTP 方法拆分为 81 项操作。所列接口的授权、模式和资源前提由各路由执行。清单模式的 `GET /v1/share-index/documents/{entry_id}` 返回 404，当前可交付的定位结果来自搜索接口。下表按接口声明统计，写入、删除和同步操作仅核对定义。[主 API 路由](../src/library/main.py#L323) · [私有清单](../src/library/share_index/catalogue.py#L216)

本阶段更新总览、工具职责、接口索引及入口文档。验收包括工具名集合、接口路径和方法、文档链接以及图表语法。55 运行代码与本地工作树版本分别见页首。后续接入时可按相同入口重新比对注册表与服务配置。

### 监控探针（3 条路径）

```text
GET                   /health
GET                   /live
GET                   /ready
```

### 目录与文件夹（3 条路径）

```text
GET / POST            /v1/folders
GET / PATCH / DELETE  /v1/folders/{folder_id}
GET                   /v1/folders/{folder_id}/download
```

### 修订及证据（8 条路径）

```text
GET / POST            /v1/file-entries/{entry_id}/pdf-revisions
GET                   /v1/file-entries/{entry_id}/pdf-revisions/{rid}
GET                   /v1/file-entries/{entry_id}/pdf-revisions/{rid}/assets/{asset_id}
GET                   /v1/file-entries/{entry_id}/pdf-revisions/{rid}/meta
GET                   /v1/file-entries/{entry_id}/pdf-revisions/{rid}/pages/{page}
GET                   /v1/file-entries/{entry_id}/pdf-revisions/{rid}/view/{page}
GET                   /v1/file-entries/{entry_id}/word-evidence/{rid}/{map_id}
GET                   /v1/file-entries/{entry_id}/word-evidence/{rid}/{map_id}/figure
```

### 检索与文件（14 条路径）

```text
GET                   /v1/discover/{entry_id}
DELETE                /v1/file-entries/{entry_id}
GET                   /v1/file-entries/{entry_id}/content
GET                   /v1/file-entries/{entry_id}/download
PATCH                 /v1/file-entries/{entry_id}/folder
PATCH                 /v1/file-entries/{entry_id}/lifecycle
GET                   /v1/file-entries/{entry_id}/metadata
PATCH                 /v1/file-entries/{entry_id}/name
GET                   /v1/file-entries/{entry_id}/path
GET                   /v1/file-entries/{entry_id}/preview-text
POST                  /v1/files/reprocess
POST                  /v1/files/{file_id}/reprocess
GET                   /v1/search
POST                  /v1/upload
```

### 问答与会话（11 条路径）

```text
POST                  /v1/chat/{session_id}
GET                   /v1/conversations/latest
GET                   /v1/conversations/{conversation_id}/attachments/{name}
POST                  /v1/conversations/{conversation_id}/cancel
GET                   /v1/conversations/{conversation_id}/events
GET                   /v1/conversations/{conversation_id}/export
GET                   /v1/conversations/{conversation_id}/export.md
POST / GET            /v1/sessions
DELETE                /v1/sessions/{session_id}
POST                  /v1/sessions/{session_id}/close
GET                   /v1/sessions/{session_id}/messages
```

### 工具网关（2 条路径）

```text
GET                   /v1/mcp/tools
POST                  /v1/mcp/tools/{name}/call
```

### 公盘私有入口（8 条路径）

```text
GET                   /v1/share-index
POST / DELETE         /v1/share-index/authorization
GET                   /v1/share-index/documents/{entry_id}
DELETE                /v1/share-index/index
POST                  /v1/share-index/pause
POST                  /v1/share-index/runs
POST                  /v1/share-index/search
POST                  /v1/share-index/sync
```

### 维护、统计与配置（13 条路径）

```text
POST                  /v1/semantic-index/rebuild
GET                   /v1/semantic-index/status
GET / PUT             /v1/settings/llm
POST                  /v1/settings/llm/models
POST                  /v1/settings/llm/test
GET                   /v1/settings/server
GET                   /v1/stats/overview
GET                   /v1/tasks/active
GET                   /v1/tasks/recent
GET                   /v1/tasks/running-count
GET                   /v1/tasks/throughput
POST                  /v1/tend
GET                   /v1/tend/{run_id}
```

### WebDAV 同步（12 条路径）

```text
PUT                   /v1/sync/webdav/config
POST                  /v1/sync/webdav/download
GET                   /v1/sync/webdav/download-plan
POST                  /v1/sync/webdav/download-selected
POST                  /v1/sync/webdav/hydrate/{entry_id}
POST                  /v1/sync/webdav/publish
POST                  /v1/sync/webdav/publish-selected
POST                  /v1/sync/webdav/pull
POST                  /v1/sync/webdav/remote-status
GET                   /v1/sync/webdav/status
POST                  /v1/sync/webdav/test
GET                   /v1/sync/webdav/upload-plan
```
