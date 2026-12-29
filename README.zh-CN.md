# Library

> English: [README.md](README.md)
> 设计文档: [DESIGN.md](DESIGN.md)
> GUI 教程: [中文](docs/GUI_TUTORIAL.zh-CN.md) · [English](docs/GUI_TUTORIAL.md)

**Library 是一个本地优先的文档解析与检索引擎，供人和 AI 使用。**

这是一个个人开发项目，首个大规模试点是部门公盘。即使不知道文件名，也可以从问题出发，
在已入库的资料中查找证据，沿引用回到原文的具体页、段落或表格。

[架构](#架构) · [对外工具与接口全表](docs/SEARCH_PHASE_25.zh-CN.md) · [技术路线与进度](#技术路线与进度) · [立即试用](#立即试用) · [使用手册](USAGE.zh-CN.md) · [MCP](#mcp-server)

## 架构

### 企业检索架构

**当前优先做路径编译和单文档编译，暂停跨文档知识编译。** Library 用目录和文件名初筛候选，DeepSeek 从单份文档的获准原文提取可定位线索。在线调查由宿主环境选择模型，可按需要查阅多份原件。PaddleOCR 仅在解析归档时按需使用。[当前范围与验收](docs/SEARCH_PHASE_26.zh-CN.md)

```mermaid
flowchart TB
    U["用户原问"] --> H["InnovateX Harness"]
    H <-->|"原问、获准的工具结果与调查决策"| Model["环境配置的在线模型 · 型号待定<br/>调查、证据判断与回答"]
    H --> C["MCP Connector · stdio"]
    C --> T["Library 搜索与回读工具"]
    T --> A["上传库检索 · 按当前身份验权"]
    A --> PG[("PostgreSQL 17 · 上传文件和目录项")]
    Owner["所有者私有入口"] --> S["公盘检索 · 路径、正文与位置提示"]
    T -.->|"私有连接待验收"| S
    S --> I[("私有 SQLite · 清单、正文、FTS 与授权")]
    F["只读公盘"] -->|"增量扫描"| I
    F -->|"计划内文件"| P["WeKnora DocReader"]
    P --> I
    P -->|"解析时按需识别图片区域"| O["PaddleOCR"]
    O --> I
    I -.->|"目录与文件名"| PathHints["路径编译 · 项目、阶段、文种、版本线索"]
    I -.->|"单份获准原生文字与位置"| D["DeepSeek · 单文档编译"]
    D -.-> Check["核验术语、文号、表头、原句与位置"]
    PathHints -.->|"初筛与排序"| S
    Check -.->|"文内定位与回读"| S
    classDef online fill:#ede9fe,stroke:#7c3aed,color:#3b0764
    classDef offline fill:#dbf4ff,stroke:#0369a1,color:#0c4a6e
    classDef ocr fill:#ffedd5,stroke:#c2410c,color:#7c2d12
    class Model online
    class D offline
    class O ocr
```

图中虚线表示隔离验证及待接入环节。公盘 OCR 和混合补文仅供私有检索定位。公盘原页视觉补读待接入。SAG-Wiki 使用独立的决策模型配置。[企业检索详图](docs/SEARCH_ARCHITECTURE.zh-CN.md) · [全库检索与知识页](docs/SEARCH_PHASE_16.zh-CN.md) · [既有主题与增量归并](docs/SEARCH_PHASE_17.zh-CN.md) · [OCR 与视觉补读](docs/SEARCH_PHASE_19.zh-CN.md) · [数据库分工](docs/SEARCH_PHASE_12.zh-CN.md) · [变更记录](CHANGELOG.md#unreleased)

### 当前可用的两条数据路径

```text
上传 / 本地镜像 → 解析与归档 → 主库（SQLite 或 PostgreSQL）+ 原件与修订存储
  ├─ 直接检索 → 候选文件
  └─ 调查问答 → 检索、读原文、按需补搜 → 带引用的回答

只读公盘 → Broker → 私有 SQLite 清单 → 所有者按路径检索
  └─ 授权范围内的 PDF / DOCX → DocReader → 可选 PDF 补识别 → 私有正文索引
```

**已入库文件**可用 `library search` 或 `GET /v1/search` 直接查找，默认查元数据，不经过 Agent。
需要跨文件核实时，Agentic Search 可以根据原文线索继续查找。例如，“项目的供应商换过吗？”
需要核对同一对象的历史资料和变更记录；仅找到两个供应商名称还不足以下结论。

**[公盘索引](docs/SHARE-INDEX.md)** 的正文解析统一使用 [WeKnora DocReader](docs/WEKNORA_INGEST.md)。
上传库选用 WeKnora 后，两端复用同一版本的 PDF 和 DOCX 解析器。Library 负责权限、原件定位、版本与检索。
大型目录可只建文件清单，无需解析器；也可在授权范围内分批提取正文。公盘正文保存在私有索引，聊天和 MCP 不能直接读取。
所有者可以手动刷新或保存授权后定时同步。分批调度的间隔不代表整个公盘的刷新周期。
启用[公盘 PDF 补识别](docs/SHARE-INDEX-BROKER.md#private-pdf-completion)后，内网 PaddleOCR 按需处理扫描页和混合页中的图片区域。公盘搜索用 `::文件编号` 查询正文，按返回的路径与物理页码核对原件。

### 技术路线：Library + WeKnora

Library 管理原件、权限、项目范围、业务版本和引用。WeKnora DocReader 负责解析；
[检索试点](docs/WEKNORA_RETRIEVAL_PILOT.md)还使用独立的 WeKnora 服务对两边已核对过的上传文档召回候选片段。
Library 重新打开当前授权修订，核对原文和位置后才能引用。试点没有把私有公盘接到 WeKnora 服务，
日常搜索也不依赖该服务。

### 搜索结果如何回到原件

公盘命中返回相对路径，PDF 正文命中还可附物理页码。搜索依据最近发布的快照，打开原件时仍须有公盘权限。
下列步骤针对上传库。把主库切换到 PostgreSQL 不会迁移公盘清单，也不会让聊天获得公盘搜索权限。

1. **解析**：只处理获准的文件，保留原件标识、修订、正文、表格、图片、位置映射和解析覆盖情况。
2. **检索**：先限定可见范围和项目，再跨文档查找候选，进入文档后按章节、页或单元格读取上下文。
3. **交付**：直接搜索返回命中位置，事实问答附上原文依据；只有证据缺失或冲突时才继续调查。达到预算后列出未核实项。

### Agent 的职责与选型

当前使用 [Python 运行时](src/library/agent/runtime.py) 调度工具、控制轮次并流式返回结果。
权限检查、检索排序、原文定位和[引用校验](src/library/agent/citation_manifest.py)由 Library 负责，版本选择规则也留在检索层。
外部 Agent 可通过 REST、CLI 或 MCP 直接检索和阅读，无需再启动一轮 Library 问答。

企业接入复用 InnovateX Harness 的 MCP Connector。宿主按环境配置调度模型和工具，Library 提供获准的检索结果和原件证据。上传库的 Python Agent 使用 Library 自己的聊天配置。

## 技术路线与进度

**试点**表示代码已入库，但只在限定场景验证；**可选**表示需要单独配置。是否已在某台服务器启用，以实际部署为准。

| 环节 | 已完成或可试用 | 未完成与验收重点 |
| --- | --- | --- |
| 1. 公盘同步 | 支持手动或定时只读刷新。全量扫描整轮发布；增量刷新只发布已确认的目录，保留其他目录上次的结果。 | 按目录核对覆盖范围。本轮未见的文件不能直接判定为已删除。 |
| 2. 解析与定位 | 公盘 PDF、DOCX 按内容和解析版本复用 DocReader 结果。可选 PDF 补识别最多并发两次请求，按原页顺序保存进度。上传库可按页、段落或表格回读。 | 分开核对路径数、去重 PDF 数和待复核页。抽查扫描表格、混合页、图注及超限文件。 |
| 3. 项目与版本 | **试点**：在本机[分析命名规律](docs/CATALOGUE_DISCOVERY.md)，按项目、地区与交付阶段[登记和检索当前稿](docs/PROJECT_QUEUE_POC.md)，[核对两类 Word 表单的字段位置](docs/PROJECT_FORM_PILOT.md)。 | 识别用途不明的目录，分开保存业务版本记录与文件修订。内部稿不能证明已递交。 |
| 4. 检索 | 公盘支持整句直查和自然问句补查。上传库可选 PDF 和 Word 正文召回、向量召回与重排序，已有 RRF 排名融合。[公盘实测](docs/SEARCH_PHASE_10.zh-CN.md) · [Word 正文](docs/WORD_REVISION_RECALL.md) · [上传库试点](docs/WEKNORA_RETRIEVAL_PILOT.md) | 分别验证关键词和向量召回，核对原件定位及失效版本拦截。 |
| 5. Agentic Search | 上传库已有 Python 多轮调查。企业 Harness 已用合成材料验证只读搜索、批量回读、缺证回答和会话隔离方案。 | 在企业桌面验证账号、工具发现、引用复开与撤权。 |
| 6. 知识编译 | 已有路径与问句规则，单文档原型已验证术语、文号和来源失效。[私有知识表](docs/SEARCH_PHASE_12.zh-CN.md) | 优先验证路径初筛和单份文档内的证据定位。跨文档归并暂停。[当前范围](docs/SEARCH_PHASE_26.zh-CN.md) |

**如何验收：** 公盘侧用扫描表内的词查正文，按返回路径和页码打开原件。上传库侧用不提示文件名或版本的问题，
验收项目范围、当前稿、引文定位和证据不足时的回答。见[检索回归用例](docs/SEARCH_ACCEPTANCE.md)。

**如何发布：** [私有部署与回滚](scripts/deploy/private/README.md)提供 Compose 参考配置、环境变量示例和切换检查。
升级前分别核对目录同步、基础解析与 OCR 重试。仅看基础解析完成率，无法判断能否安全切换。

## 立即试用

### Web GUI

浏览器 GUI 位于 `frontend/`。开发模式下先启动后端，再启动 Vite 开发服务器:

```bash
library serve            # 后端(任务 runner 默认内置在进程中运行)
cd frontend
npm install
npm run dev              # 打开 http://localhost:5173
```

如需连接远程后端，可在 Settings 页设置 API base URL；默认配置下 Vite 会把
`/v1` 和 `/health` 代理到 `http://127.0.0.1:8000`。

### CLI 快速开始

```bash
python -m venv .venv

# Windows PowerShell
.\.venv\Scripts\Activate.ps1

# macOS / Linux
source .venv/bin/activate

pip install -e ".[dev]"
library init
```

编辑 `.env`:

```ini
LIBRARY_API_HOST=127.0.0.1
LIBRARY_API_PORT=8000
LLM_DEFAULT_PROVIDER=openai
LLM_DEFAULT_API_KEY=sk-...
LLM_DEFAULT_MODEL=gpt-4o-mini
```

启动内嵌 CLI + API + worker:

```bash
library
```

然后:

```text
library> /upload paper.pdf /
library> 比较一下 raft 和 paxos
```

`library` 命令是单进程——server / worker / CLI 全在里面,不需要开
第二个终端。第一次启动会自动初始化数据库 schema,不需要手动跑 migration。
托管部署可在发布前执行 `library-db-prepare`，然后为 API 和 worker 都设置
`RUNTIME_SCHEMA_BOOTSTRAP_ENABLED=false`，避免副本启动时并发执行 DDL。

如果希望 Web GUI、CLI、MCP、通过 skill 驱动的自动化或外部 HTTP 客户端共用
同一个后端,启动可复用的 HTTP 后端:

```bash
library serve
```

`library serve` 会读取 `.env` 里的 `LIBRARY_API_HOST` 和
`LIBRARY_API_PORT`,并把当前实际 URL 写到
`LIBRARY_HOME/runtime/server.json`。Web GUI 和 CLI 会自动发现这个文件;
skill 只要调用 `library` CLI,也会继承这套发现逻辑。显式传入
`--server URL` 或设置 `LIBRARY_SERVER` 时仍然优先使用显式配置。

默认你的文件以真实文件夹形式存在 `~/LibraryData/library/...` 下。可以
在 Finder 里浏览、用 `rsync` / `git` 备份、用任何编辑器修改——库就是
你的文件夹,library 只负责索引。在 library 之外改了文件后,跑
`/check` 看 diff,`/ingest --all` 同步。

`LIBRARY_HOME=/some/path` 把整个目录(db + library + cache)挪到
任意位置。

## 可以这样问

```text
比较一下这篇 Raft 论文和我的 Paxos 笔记。
从日志和复盘文档里整理事故时间线。
哪些上传的论文支持这个结论,哪些反对?
总结这个表格,并标出结论用到了哪些行。
把这个文件夹整理成一份带引用的研究简报。
```

## CLI

`library` 是 Claude-Code 风格的 REPL。`/` 开头是 slash 命令,其他
内容直接发给 agent。

不带参数的 `library` 会进入交互式 REPL。同一套能力也提供 one-shot
子命令,方便脚本、CI、skill 或不使用 MCP 的 agent 调用:

```bash
library ask "比较这篇 Raft 论文和我的 Paxos 笔记"
library search "raft consensus" --json
library info <entry_id> --json
library discover <entry_id> --top-k 12 --json
library check --json
library ingest --all --yes --json
library reprocess failed --json
```

one-shot 命令和 REPL 使用同一套后端发现模型:显式 `--server URL`,然后是
`LIBRARY_SERVER`,再读取 `LIBRARY_HOME/runtime/server.json`,最后回退到
embedded backend。默认文本输出给人看;`--json` 会让 stdout 保持结构化,便于自动化解析。

```
/help                           列出所有命令
/upload <local> <remote>        从外部拷文件进库
/check                          对比磁盘和 db(只读)
/ingest <vault_path>            同步单个文件
/ingest --all                   同步整个库
/reprocess failed               重跑所有 failed 文件
/reprocess folder <id> failed   只重跑某个文件夹子树里的 failed 文件
/discover <entry_id> [N]        查看语料库为它链接到的 entry
/discover <entry_id> --all      包含未 vetted 的 raw relation signal
/discover <entry_id> --vet      为该 entry 的直连 raw signal 排后台 vet
/tree                           文件夹树
/ls [parent_id]                 列文件夹
/cd <path>                      切换"远端 cwd"(用于相对路径上传)
/search <query>                 按文件名 + summary 召回
/info <entry_id>                查看 entry 的用户可见 metadata + summary
/download <entry_id|folder_id>  文件 → 字节;文件夹 → zip
/export [<conv_id>]             把对话 + 引用打包成 zip
/mode [auto|quick|deep]         查看或切换 chat 模式
/clear  /  /new                 结束 / 开始 chat session
/quit
```

默认 `auto` 会让 planner 用纯文本 `BUDGET:` 控制线选择 quick/standard/deep
预算，并在工具仍产出新证据时自动升级；`/mode quick` 和 `/mode deep` 仍保留为
手动强制模式。

## MCP Server

也可以把 Library 作为 stdio MCP server 暴露给 Claude Desktop 或其他
支持 MCP 的 agent:

```bash
library mcp
# 或
library-mcp
```

MCP server 使用和 CLI 相同的后端发现模型:显式 `--server URL`,然后是
`LIBRARY_SERVER`,再读取 `LIBRARY_HOME/runtime/server.json`,如果没有
正在运行的后端,最后启动 embedded backend。MCP 客户端配置里使用和 CLI
相同的 `LIBRARY_HOME`、数据库、存储以及可选 provider 环境变量即可。

上传库通用 stdio 共提供 17 项工具，其中 10 项只读工具也通过 HTTP 提供。
外部 Agent 可依次调用 `recall_knowledge`、`read_entries_metadata` 和 `read_files` 自行调查。
另 7 项工作流包括 `ask_library`、`search_files`、`get_file_metadata`、`upload_file`、
`download_file`、`download_folder` 和 `export_conversation`。所有者隔离会话提供
`share_search` 和 `share_read`，授权原页后可启用 `share_read_page`。宿主在交付前复核引文或页图。
[接入示例与部署状态](docs/SEARCH_PHASE_25.zh-CN.md) · [单页回读与引用复开](docs/SEARCH_PHASE_30.zh-CN.md)

一次对话 turn 渲染成事件流:

```
library> 比较一下 raft 和 paxos
⠋ planning the investigation...
⠋ calling recall_knowledge(text=["raft", "paxos"])
⠋ calling read_files(entry_id=...)
⠋ investigator thinking...
✓ answer ready

# Raft vs Paxos
Raft 把 Paxos 拆成三个相对独立的子问题……
[^a]: entry_id=...

  [tokens in=3300 out=340 tools=2 llm_calls=3 4521ms]
```

## 已入库文档的解析与检索

后台任务负责解析文件、整理目录和标签、维护索引。问答时，Agent 可以参考此前的调查笔记
（`journal`），再回到原文核实。聊天中的“快速”和“深入”控制调查预算；即使选“快速”也可能调用模型。
只想找文件时，用 `library search`。

### 解析格式

- 文本、Markdown、代码和日志（含轮转日志）。
- PDF 文字层和原页，按配置使用 OCR 或视觉模型处理扫描件与图片。
- DOCX、PPTX（按幻灯片读取）、CSV、XLSX、Parquet 等文档和表格。
- ZIP、TAR、7z、RAR 等压缩包，可按包内文件读取。

### 混合召回

调查问答优先用 `recall_knowledge` 查找候选材料：

```
用户问题
  → recall_knowledge
      → resolve_tag
      → search_journal
      → search_metadata(tags/text)
      → 可选 PDF / Word 正文片段召回
      → 可选 semantic recall
      → RRF 风格合并打分
      → 可选 rerank
      → quota 或 rerank evidence selection
  → read_entries_metadata
  → read_files
  → 带引用答案
```

embedding 和 rerank 都是可选能力,不会隐式复用 chat / vision / ingest 的
API key。默认 embedding 配置面向百炼/DashScope 的 `text-embedding-v4`;
如果安装 `sqlite-vec`,semantic index 会额外写入 `vectors.sqlite`,否则走文件
索引 fallback。当前公开 CLI 的 semantic index 构建命令主要服务 eval 数据集;
普通库可在 GUI/API 中排队重建默认 semantic index,用于更换 embedding 模型或
维度后的全量重嵌入。ingest 成功后也会在 semantic recall 已配置时刷新该文件的
semantic 向量。
全库重建通过 `SEMANTIC_REBUILD_PAGE_SIZE` 分页读取数据库；词法候选如果缺少
章节定位，会在 `SECTION_BACKFILL_MIN_SCORE` 阈值以上回填限定在该文件内的
最佳语义章节，不会因此扩大候选集合。
按内容去重的上传不会复活已经软删除的文件行。重复上传未完成或失败内容时会
恢复 ingest；重复上传已就绪内容时会排单文件 semantic 刷新。只有 provider、
model、维度和章节文本 hash 都与当前 embedding 配置一致时，刷新才会复用旧向量。

每个 LLM profile 都可以显式声明请求方言、上下文窗口、tokenizer、图片/工具/
temperature 能力和输出 token 参数名，设置界面也可编辑这些字段；运行时不再
根据网关 URL 猜测方言。超过模型窗口的会话请求会按 token 压缩为结构化
checkpoint，但数据库中的原始 turn 不变；`CONVERSATION_COMPACTION_*` 与证据
压缩完全独立。会话指标还会按 `AGENT_CACHE_SLO_*` 阈值输出缓存 SLO 的
`met`、`breached` 或 `insufficient_data` 三态结果。

metadata 文本检索在 SQLite 和 Postgres 两种部署形态下都有索引:SQLite 使用
FTS5 trigram 表;Postgres 使用 `to_tsvector` / `websearch_to_tsquery`
表达式 GIN 索引。短中文词通过字面匹配补充召回。PostgreSQL 在分页前优先排列项目编号和中文标题命中，
仍需核对原件所属项目及版本。

journal 召回会在读取时校验引用 entry:如果旧笔记指向已删除 entry,或源文件
在笔记写入后重新 ingest,笔记仍保留用于审计,但会标记为 stale 并排在当前
有效笔记之后。后续 reflect 如果发现同一 entry 的旧 journal 结论被直接矛盾,
会把旧行标记为 invalidated;默认活跃召回会隐藏它,审计查询仍可显式包含。

### 评测结论

以下是本地 SciFact 数据集上的评测结果：

- `library eval ablation-run` 可以输出 retrieval 组件消融矩阵,
  对比 metadata-only、relations、semantic recall、rerank 和 full recall
  的候选池指标差异。
- `library eval load-run` 可执行有界并发检索压测，输出请求速率、错误率、
  p50/p95/p99、Hit@K 和 MRR，并可用阈值让不达标的运行返回非零退出码。
- 300 条 retrieval,`recall_knowledge` + rerank top-80: MRR 0.7226,
  hit@10 0.8800,hit@100 0.9133。
- 300 条 bounded answer-run,rerank top-80 + quota: evidence hit 0.8667,
  citation hit 0.7133,label accuracy 0.8085。
- 30 条端到端报告对比:ReAct 赢 26 条,one-shot RAG 赢 2 条,平 2 条,
  timeout 1 条。

这组报告对比的是 Python 多轮调查与单次 RAG。公盘试点与企业 Harness 的问答效果需用业务原问另行验证。

### Discovery(减少 agent 循环次数)

调查员一旦找到一个相关 entry,discovery 层立即把可能的邻居塞给它——
下一步不需要再烧一轮 search + read_files。三个 miner 先写廉价 raw signal;
`/discover` 默认只读已经缓存的 vetted 图,不会在普通浏览时触发 LLM。
需要判断该 seed 的直连 raw signal 时,显式运行 `/discover <entry_id> --vet`;
它只排后台任务,当前响应仍然是纯读结果。

```
mine_session_cooccurrence    journal 里 X 和 Y 在同一对话中被提及
mine_tag_overlap             Jaccard ≥ 0.30 且共享 ≥ 2 个 tag
mine_citation_graph          X 和 Y 在同一 agent 答案中被同时引用
                ↓
       entry_relations(原始,带 source_kind)
                ↓
   /discover --vet 排后台 vet  LLM 关卡,逐对判断 → vetted=True/False
                ↓
       entry_relations.vetted=True(干净的图)
                ↓
   services.recommend.find_related   带重启的 random walk,alpha=0.15
                ↓
   /discover <entry_id>            CLI 入口
   search/get_metadata.related_entries   预填 top-3 / top-8
```

Miner 由 periodic dispatcher 驱动。批量 `vet_relations` 默认关闭;如需提前
批量判断关系,设置 `RELATION_BACKGROUND_VETTING_ENABLED=true` 或手动运行 `/tend`。
临时只判断某个 seed 的直连关系,用 `/discover <entry_id> --vet`。

完整设计见 [`DESIGN.md`](DESIGN.md)。

## API

业务 endpoint 全在 `/v1/`:

```
POST /v1/upload                        上传文件
GET  /v1/folders                       文件夹树
GET  /v1/file-entries/{id}/...         单文件操作
GET  /v1/search                        metadata 召回
POST /v1/sessions                      开 chat session
POST /v1/chat/{session_id}             chat(SSE 流)
GET  /v1/conversations/{id}/events     按 SSE 游标续播
POST /v1/conversations/{id}/cancel     主动停止后台 turn
POST /v1/sessions/{id}/close
GET  /v1/conversations/{id}/export     导出对话 zip
GET  /health                           liveness probe(无版本)
GET  /live                             仅进程存活
GET  /ready                            数据库与存储就绪探针
```

`POST /v1/chat/{session_id}` 返回 `text/event-stream`。事件:
`conversation` / `planning` / `plan` / `thinking` / `tool_call` /
`tool_result` / `answer` / `error` / `done`。CLI 状态机就是按这些事件
渲染的。

请求体支持 `{ "query": "...", "mode": "deep" }` 或
`{ "query": "...", "mode": "quick" }`;省略 `mode` 时默认走 `auto`,
由 planner 选择预算档位。

## 配置

`.env`:

```ini
LIBRARY_HOME=~/LibraryData     # 一个根目录;db + library + objects 都在这下面
DB_BACKEND=sqlite                # 或 postgres
RUNTIME_SCHEMA_BOOTSTRAP_ENABLED=true # 托管迁移完成后可设为 false

STORAGE_BACKEND=mirror           # 默认。文件以可读文件夹形式存:
                                 #   <home>/library/research/llm/paper.pdf
                                 # 备选:'local'(UUID 扁平,dedup,
                                 # 高频改写场景快约 5 倍)/ 's3'

WORKER_ENABLED=true              # embedded 模式默认开
WORKER_SCHEDULER_ENABLED=true    # false 时仍处理普通任务,但不运行周期调度
WORKER_RETRY_BASE_SECONDS=60      # 任务重试指数退避起点
WORKER_RETRY_MAX_SECONDS=3600     # 任务重试退避上限
LIBRARY_UPLOAD_MAX_BYTES=0     # 单文件上传上限;0 = 不限制
LIBRARY_DOCUMENT_LIMIT=0          # 全局可选容量门禁;0 = 关闭
LIBRARY_STORAGE_BYTES_LIMIT=0
INGEST_BACKLOG_LIMIT=0
CHAT_CONCURRENCY_LIMIT=0
MAINTENANCE_DAILY_TOKEN_BUDGET=0 # 后台维护 24 小时滚动 token 上限;0 = 不限制
RELATION_BACKGROUND_VETTING_ENABLED=false

LLM_DEFAULT_PROVIDER=openai      # openai / openai-compatible / anthropic
LLM_DEFAULT_API_KEY=sk-...
LLM_DEFAULT_BASE_URL=
LLM_DEFAULT_MODEL=gpt-4o-mini
LLM_REFLECT_MODEL=gpt-4o
LLM_VISION_MODEL=gpt-4o

EMBEDDING_API_KEY=
EMBEDDING_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
EMBEDDING_MODEL=text-embedding-v4
SEMANTIC_RECALL_ENABLED=false
SEMANTIC_INDEX_BACKEND=auto      # auto / file / sqlite-vec
SECTION_EMBEDDING_MAX_SECTIONS=200 # 0 = 仅保留文档级向量

RERANK_ENABLED=false
RERANK_API_KEY=
RERANK_BASE_URL=https://dashscope.aliyuncs.com/compatible-api/v1
RERANK_MODEL=qwen3-rerank
EVIDENCE_SELECTION=quota         # quota / rerank

AGENT_PLAN_MAX_TOKENS=2048
AGENT_EXECUTE_MAX_TOKENS=4096
AGENT_MAX_PARALLEL_TOOL_CALLS=8
AGENT_FINAL_ANSWER_CONTINUE_TURNS=3
AGENT_FINAL_ANSWER_MAX_CHARS=120000

LLM_INGEST_MAX_TOKENS=1200
LLM_INGEST_CONCURRENCY=4
LLM_VISION_SUPPORTS_VISION=true

LIBRARY_SERVER=               # 非空 = 远程模式,跳过 embedded
```

OpenAI 兼容 endpoint(Together / Groq / DeepSeek / 本地 vLLM / ollama)
通过 `LLM_*_BASE_URL` 切换。

`MAINTENANCE_DAILY_TOKEN_BUDGET` 只限制后台维护 LLM 用量。预算耗尽时,
`restructure_catalogs`、`vet_relations`、`propose_views` 会延后到后续 tick;
上传 ingest 与对话 reflect 不受这个预算限制。

关系发现默认纯读:`/discover` 只读已经 vetted 的图,不会在请求里调用 LLM。
如需为某个 seed 判断直连 raw signal,运行 `/discover <entry_id> --vet`;
如需后台提前批量 vet,设置 `RELATION_BACKGROUND_VETTING_ENABLED=true`。

长调研答案如果在最终回答阶段撞到模型 token 上限,运行时会在服务端续写,
GUI 仍然只收到一个合并后的 `answer` 事件。可用
`AGENT_FINAL_ANSWER_CONTINUE_TURNS` 和 `AGENT_FINAL_ANSWER_MAX_CHARS`
调节续写轮数与最终答案字符上限。

每个对话事件会先写入持久事件表再交付。SSE 使用单调 `id` 游标，Web GUI 与 CLI
会从最后游标自动续播；`GET /v1/conversations/{id}/events` 也支持
`Last-Event-ID`。断开查看连接不会取消后台 turn，只有显式 cancel 才会终止并
持久化终态错误事件。

### 可靠性与恢复边界

每次任务领取都会生成独立 delivery owner token。心跳、完成、重试和过期 lease
恢复都必须同时匹配 owner 与预期 lease，因此旧 worker 在任务被其他 worker
接管后不能再提交结果或重试；owner 丢失时，本进程中的旧 handler 也会取消。
任务退避在 `WORKER_RETRY_BASE_SECONDS` 与 `WORKER_RETRY_MAX_SECONDS` 之间
指数增长；periodic dispatcher 使用时间槽去重键，当前 tick 不会再吞掉自己的
继任 tick。数据库启动升级时，会先把旧库中重复的 active dedup 任务收敛为最可
执行的一条，再安装唯一约束，无需手工修库。
队列专用 worker 可设 `WORKER_SCHEDULER_ENABLED=false`：普通任务照常处理，
但不会创建或领取 `periodic_tick`。
保留期清理会分批删除审计记录、终态任务投递记录、task outcome 和持久聊天事件；
pending/running 任务不会进入清理范围。

`LIBRARY_UPLOAD_MAX_BYTES` 在 multipart 数据流入时、Starlette spool 之前
生效；文件字节精确计数，表单 metadata 另有独立上限。上传提交结果不明确时会
执行补偿清理，本地 `.part` 会删除，失败的 S3 multipart 会 abort；物理对象删除
由可重试的持久任务表达。PostgreSQL 部署还会用 transaction advisory lock
串行化冲突工具作用域、并发 turn 和容量 check-and-create。使用 transaction
pooling 代理时应设置 `POSTGRES_PREPARED_STATEMENT_CACHE_SIZE=0`，此时 asyncpg
使用唯一 prepared statement 名称。`/live` 只检查进程，`/ready` 会并发检查
数据库和存储，任一依赖超时或失败即返回 503。
本地安装保持 `RUNTIME_SCHEMA_BOOTSTRAP_ENABLED=true` 即可；托管部署可先
统一执行 `library-db-prepare`，再设为 false，使 API/worker 副本启动不碰 DDL。

有意不支持的服务运行时能力仅限于必须更换数据模型的部分：组织/用户与
ACL/RLS 多租户隔离、共享知识库 slug、provider attempt envelope 表，以及外部
job queue 数据库对账。本项目保留单知识库 ownership，持久 chat 交付和自己的
`tasks` 队列都在这一模型内完成。

## 部署形态

**默认(embedded)**:`library` 在自己进程里挂 FastAPI + TaskRunner。
HTTP 不经过 socket——`httpx.ASGITransport` 直接调 ASGI app。99% 场景
应该用这个。

```
   ┌──────────────────────────────────────┐
   │  library  (CLI + ASGI + worker)   │
   └──────────────────────────────────────┘
```

**多机部署**(可选):server 拆成独立进程,CLI 通过 HTTP 连。SQLite
同时只允许一个写进程——多机部署用 Postgres。

```
   ┌─────────────┐         ┌──────────────────┐
   │  library │   HTTP  │  uvicorn server  │
   │     CLI     ├────────►│  library.main │  (WORKER_ENABLED=true)
   └─────────────┘         └────────┬─────────┘
                                    │  共享 Postgres + storage
```

```bash
library serve --host 0.0.0.0 --port 8000
library --server http://server.lan:8000
# 如果 server 设置了 LIBRARY_API_TOKEN:
library --server http://server.lan:8000 --api-token "$LIBRARY_API_TOKEN"
# 或写入持久配置: LIBRARY_SERVER=http://server.lan:8000 -> ~/.library/.env
```

### 多设备同步

不要用 Dropbox、Syncthing、iCloud Drive、OneDrive 等文件同步工具同步正在
运行的 `LIBRARY_HOME`。SQLite 和 mirror/local 存储在并发复制下可能损坏。
多设备共享请使用 Postgres + S3 兼容对象存储的 remote 部署形态。

### WebDAV 知识库快照

v0.3.0 起 Library 支持 WebDAV knowledge-pack 同步。它不会同步运行中的
SQLite、cache、runtime 或任务队列，而是把当前知识库导出成可验证快照:

```text
latest.json
snapshots/<snapshot_id>/manifest.json
snapshots/<snapshot_id>/entries.jsonl
snapshots/<snapshot_id>/folders.jsonl
snapshots/<snapshot_id>/tags.jsonl
blobs/sha256/<prefix>/<sha256>
```

在 Settings -> WebDAV sync 中配置 URL、用户名、密码和远端路径。Library 左侧
工具栏的云按钮会发布本机快照到 WebDAV。另一台设备可在 Settings 里 Pull
metadata,先导入文件名、摘要、标签、catalog 和关系;这些条目会出现在 Library
中,但原始文件还未下载。打开远端条目时可按 sha256 从 WebDAV hydrate 到本地,
完成后再预览、下载或引用原文。

## 文档

- [USAGE.zh-CN.md](USAGE.zh-CN.md): 使用和运维手册。
- [DESIGN.md](DESIGN.md): 数据模型、检索设计、任务系统和关键不变量。
- [docs/LAUNCH.md](docs/LAUNCH.md): 宣传文案、social preview 和社区发帖模板。

## 开发

```bash
uv run ruff check src tests
.venv/Scripts/python tests/test_agent_e2e.py
for t in tests/test_*_e2e.py; do .venv/Scripts/python "$t"; done
```

测试覆盖 upload / ingest / reflect / dispatcher / lifecycle / restructure /
agent runtime / agent tools / CLI / image / pdf / pdf-OCR / docx /
spreadsheet / container / git / archive pipeline / mirror 存储 /
scan + sync / discovery / semantic index fallback / recall-rerank scoring /
eval 命令等路径。

## License

Copyright (c) 2026 weifu1997

AGPL-3.0-or-later。完整条款见 [LICENSE](LICENSE)。

如果你以网络服务的形式运行修改过的 Library,AGPL 要求你向你的用户
公开对应源码。
