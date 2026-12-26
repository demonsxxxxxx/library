# 企业文档检索与知识编译

[整体架构](../README.zh-CN.md#企业检索架构) · [现有数据路径](../DESIGN.md#where-a-document-goes) · [变更记录](../CHANGELOG.md#unreleased)

Library 服务于当前账号获准访问的文档。部门公盘是首个试点。项目编号、地区和阶段只在用户提供或能从上下文确认时用于限定范围。制度、流程和跨部门问题也可以从标题与正文开始调查。

| 环节 | 执行方 | 输入与产物 | 接入状态 |
| --- | --- | --- | --- |
| 文档解析 | Library、WeKnora DocReader v0.9.1 | 已获准的 PDF 和 DOCX → 正文与位置线索 | 已有，公盘按解析计划选取文件 |
| 图片文字识别 | PaddleOCR | 扫描页、混合页的候选图片区域 → 合并到对应物理页的文本 | 可选，按需处理 |
| 离线知识编译 | **DeepSeek** | 获准的归档片段 → 业务别名、实体、文档用途、关系与来源 | 目标设计，持久化和增量维护待实现 |
| 在线调查与回答 | **GPT-6 Luna**（`DSH-Assistant`） | 原问和工具结果 → 搜索决策、回读选择、澄清或带引用的回答 | 企业连接器已用合成材料验证 |
| 来源与访问控制 | Library | 当前身份、来源、代次、修订和位置 → 授权核验与原件交付 | 已有私有索引和原件核对机制，桌面端到端验收待完成 |

## 离线加工

```mermaid
flowchart TB
    Source["只读公盘 · 已授权目录"] --> Scan["扫描并发布清单变更"]
    Scan --> Paths[("文件名、路径与来源代次")]
    Scan -->|"计划范围内的新增或修改"| Parse["WeKnora DocReader v0.9.1"]
    Parse --> Merge["归档正文与位置，按物理页合并 PDF 补文"]
    Parse -->|"需要补识别的 PDF"| OCR["PaddleOCR · 提取图片文字"]
    OCR --> Merge
    Merge --> FTS[("私有正文与全文索引")]
    FTS -.-> Filter["核对模型授权和片段指纹<br/>排除公盘 OCR 及来源不明的混合片段"]
    Filter -.->|"需重新编译的片段"| DS["DeepSeek · 编译业务知识"]
    DS -.-> Knowledge[("别名、实体、用途、关系与证据位置")]
    Knowledge -.-> Topic["可选 Wiki 主题页与导航"]
    Scan -.->|"已确认删除、换版或撤权"| Hide["使受影响的来源关联失效"]
    Hide -.-> Knowledge
    classDef model fill:#dbf4ff,stroke:#0369a1,color:#0c4a6e
    classDef ocr fill:#ffedd5,stroke:#c2410c,color:#7c2d12
    class DS model
    class OCR ocr
```

实线表示现有公盘加工能力，虚线表示计划接入的知识编译与维护。公盘试点采用词法检索，全库向量召回处于关闭状态。搜索使用归档时写入的 OCR 文字。清单覆盖、正文就绪、页面覆盖分别计量。原件有图片时，还需核对实际图文位置和可读性。[公盘解析](SHARE-INDEX.md) · [PDF 补识别](SHARE-INDEX-BROKER.md#private-pdf-completion)

**模型访问边界**

公盘 OCR 数据仅用于私有检索和定位。企业接入时，Library 需要在离线编译和在线工具返回前分别核对模型授权与文本来源。原生文字与 OCR 补文合并后，无法区分来源的片段也留在私有索引内。若答案只存在于这些片段，向获准用户提供原件核对入口，模型按证据不足处理。[公盘 OCR 约束](SHARE-INDEX-BROKER.md#private-pdf-completion) · [按页合并逻辑](../src/library/share_index/ocr_queue.py)

编译结果用于扩充检索词和筛选候选。每条关联记录支持它的来源、修订、页段和适用范围。别名保留方向和歧义，区分申请、回复、签发、撤销等不同用途。Wiki 主题页可整理冲突和生效时间，导航指向候选，事实引用落在原件。

OCR 补文可以在原件摘要与解析版本相同的情况下改变正文。编译时还需检查所用页段指纹和编译规则版本。对内容相同的多条路径，分别核验权限和适用范围。发生冲突时保留各自出处，换版或撤权时先停止交付受影响的证据。[正文发布](../src/library/share_index/body.py) · [补文写回](../src/library/share_index/ocr_queue.py)

## 在线调查

```mermaid
sequenceDiagram
    actor User as 用户
    participant Harness as InnovateX Harness
    participant Luna as GPT-6 Luna
    participant Tools as Library 搜索与回读
    participant Source as 授权索引与原件
    User->>Harness: 业务原问与可用上文
    Harness->>Luna: 问题和工具说明
    loop 在工具预算内按证据补查
        Luna-->>Harness: 选择检索词或需要回读的候选
        Harness->>Harness: 检查工具范围，回读前逐项核对本会话候选 ID
        Harness->>Tools: 执行通过检查的搜索或批量回读
        Tools->>Source: 核验当前权限、来源与修订
        Source-->>Tools: 命中线索、原文位置或覆盖缺口
        Tools-->>Harness: 返回会话候选 ID 或已读证据，排除公盘 OCR 数据
        Harness->>Harness: 记录本次搜索返回的候选和成功回读的证据
        Harness->>Luna: 提交获准的工具结果
    end
    Luna-->>Harness: 结论及引用，或待澄清事项
    opt 回答包含事实引用
        Harness->>Harness: 交付前对照 Library 已读证据核验引用（待接入）
    end
    alt 证据充分且核验通过
        Harness-->>User: 交付通过核验的回答和出处
        opt 用户点击出处
            User->>Harness: 请求复开原件
            Harness->>Tools: 经回读通道复核当前权限、来源与修订
            Tools->>Source: 重新验权并定位原件
            Source-->>Tools: 授权结果及修订状态
            Tools-->>Harness: 返回获准的原件入口或拒绝原因
            Harness-->>User: 打开对应原件或提示引用已失效
        end
    else 证据不足、冲突或访问失效
        Harness-->>User: 说明已确认部分与缺口，必要时追问
    end
```

图示为目标交互。Harness 复用 MCP Connector 和 stdio，向 Luna 提供搜索和回读能力。隔离实验中的 `share_search`、`share_read` 是临时工具名。现有 Python Agent 在 `finish_research` 时核对 `read_files` 历史。企业入口还需把 Library 的核验规则接入回答交付环节，并在用户复开时重新验权。[上传库引用校验](../src/library/agent/citation_manifest.py)

- **搜索**先按当前权限限定范围，文件名与正文独立召回，合并排序后保留来源。路径用于初筛和交付。正文覆盖不足时返回可回读的标题候选，并说明缺口。
- **回读**使用本次会话候选 ID，核对来源、代次和修订。按用户目的区分草稿、递交件与批准件，页码描述原件中的物理位置。
- **交付**核对每个事实所需的主体、条件、时间和原文。点击时重新验权，引用失效则明确提示。多项目问题逐个报告覆盖情况。

## 试点边界与验收

现有上传库使用 Python Agent 和通用 MCP。公盘保留所有者专用私有索引。企业只读入口应在工具发现和实际调用两处限定搜索与回读，并沿用现有账号认证。真实文件进入编译模型或在线模型前，分别核实允许的内容范围。员工试用前完成按账号过滤与撤权复验。[公盘隔离验收](SEARCH_ACCEPTANCE.md#verify-the-private-catalogue-separately)

### 合成材料联调

| 验证对象 | 观察结果 | 适用范围 |
| --- | --- | --- |
| Luna 证据选择 | 有效文件仅正文命中且排第三时，批读后引用正确物理页。只剩申请和撤销件时，说明缺少现行依据。 | 两种资料条件下的同一道合成问题 |
| MCP 工作区 | 将连接从 A 移到 B 后，A 的搜索与回读均被拒绝。B 可以搜索和回读。 | Harness 工作区范围，使用合成目录 |
| 会话候选 | 共用 stdio 进程时，测试工具接受了另一会话的旧 ID。加上宿主端会话检查后，跨会话回读、混入未登记 ID 的批读、工作区移回和同名会话重建后的旧 ID 均被拒绝。重新搜索后可回读。 | 隔离实验中的临时绑定，正式接入待实现 |

Harness 试验通过 `tools/result` 按当前 Agent 实例登记搜索返回的 ID，使用 `tools.guard` 在回读前逐项核验。会话结束或连接作用域变更时清除登记。Library 仍需按调用身份重新核对来源权限、代次和修订。用户点击历史引用时，按当前权限重新定位已引用的原件。

### 企业桌面待验

在试点安装包内使用企业账号验证模型目录、工具发现、原件复开和撤权。工作区切换和文件授权撤销分别验收。真实盲测分别记录必要证据 Recall@5、阶段与版本、整题正确性、有效引用、拒答、时延与费用。
