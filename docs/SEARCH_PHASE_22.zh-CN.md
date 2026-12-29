# P22 · Agentic Search 私有工具与引用核验

2026-12-28 · Library f043dbe 工作树 · 55 所有者试点 · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [P11 入口约定](SEARCH_PHASE_11.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

## 目标与实现

让 Agent 使用 Library 检索原问、按缺口补搜、批量核对原文。候选必须来自现有所有者搜索接口，宿主只接受本会话成功读取的引文。P22 在隔离环境验证，企业桌面接入待验。

| 操作 | Agent 可用输入 | 结果和下一步 |
| --- | --- | --- |
| `share_search` | 首轮交完整 `query`。补搜时保留原问，另给 `terms` 中的 1–3 个正文短语，每个至少三字 | 返回会话 ID、标题、大小或页等定位提示及可读标记。窗口满时建议换更具体的词。 |
| `share_read` | 1–3 个可读候选 ID，可带 `term` 和字符起点 `start` | 单份最多 1,600 字符，命中前最多 320 字符。按 `next_start` 续读，按 `next_match` 定位下一处。无匹配时明确报告缺口。 |
| 宿主 `verify` | 已读证据 ID 与逐字引文列表 | 在同一授权快照逐条复核唯一匹配。任一条失败即拒绝整组。成功后宿主获得路径、文档摘要值和从零开始、右端开区间的字符位置。 |

受信宿主在私有索引进程内为每个对话创建独立 `owner_session(allow_docx=...)`，按路径和内容摘要判定原生 Word 读取权限。把该实例作为 `session_tools` 交给现有 `run_stdio_server`。该连接只发现和分发两个工具，核验由宿主调用。通用上传库沿用自己的注册表。试验文件已从私有镜像构建上下文排除。[MCP 分发](../src/library/mcp_server.py#L709) · [工具实现](../tools/share_agent.py) · [构建范围](../scripts/deploy/private/Dockerfile.dockerignore)

## 数据与权限

- 搜索经已有 Unix socket 调用 `POST /v1/share-index/search`。补搜使用现有正文短语语法，以问句中的项目码作路径初筛，按目录复核项目、阶段和地区。多组结果按名次交错、按路径去重。底层每次限 25 条，目录复核后可能损失召回。当前只返回计划内已就绪的候选。[所有者路由](../src/library/api/routes_share_index.py#L294) · [短语召回](../src/library/share_index/body.py#L435)
- 读前和交付核验前通过现有状态接口复核来源和授权。工具后端以只读连接按命中路径核对发布代次、解析计划、活动授权、大小、修改时间、解析修订和内容摘要。按内容 ID 取已归档文本。PDF 只交付定位信息，OCR 记录对应的文字排除在回读范围外。[回读](../tools/share_agent.py#L265) · [OCR 范围](SEARCH_PHASE_19.zh-CN.md)
- 搜索接口只返回定位信息。试验用同一 SQLite 连接的 `data_version` 检测搜索、回读和引文核验之间的提交。无关索引更新也会使旧 ID 失效，需要重新搜索。验收依据为当前已发布索引，SMB 实时复开和索引刷新间隔内的变动仍待核验。[核验](../tools/share_agent.py#L326)

## 55 原问回放

在所有者容器内将工作树代码载入一次性受保护进程。用内存输入输出流驱动真实 stdio 分发，完成 MCP 2025-06-18 初始化、工具发现与调用。搜索走 55 正在运行的私有接口。测试程序按原问中的事件词补搜，优先读标题含 final 的候选，再按原排序补足三份。各份按自身表头定位列。业务问题、原文、路径和数值仅用于私有验收。

| 步骤 | 最终一次回放 | 耗时 |
| --- | --- | ---: |
| 完整原问 | 0 个候选 | 168.93 ms |
| 业务短语补搜 | 底层窗口已满，筛后 14 个候选，其中 12 个可读 | 23.95 ms |
| 一次批读 | 读取筛后第 9、1、2 项，三份各得到三组批号和批量，各组一致 | 66.38 ms |
| 宿主核验 | 3 个不同文件摘要，共 3 条表头和 9 条数据行，12/12 通过 | 58.56 ms |
| 初始化到核验完成 | 包含消息分发、选读和字段比对 | **323.62 ms** |

另改动一条引文，整组被拒。该题属于已知开发题，补搜与选读使用预先指定的策略。计时范围为已启动进程内单次回放，模型决策、答案生成和桌面交互待测。原表使用“批量”，适用版本及业务问法中的“产量”口径需要另核。标题里的 final 只作选读提示。

## 回归与下一步

本机定向测试 82 项通过，其中私有工具 13 项。覆盖原问和补搜、逐字引用、跨会话拒绝、混合无效 ID、同代变更、授权轮换、错误信息裁剪和 OCR 隔离。Ruff 通过。额外的 CLI 回归收集时报 `ModuleNotFoundError: No module named 'glowpy'`，需使用具备项目锁定依赖的环境复测。[工具测试](../tests/test_share_agent.py) · [通用工具测试](../tests/test_mcp_server_unit.py)

~~~sh
python -B -m pytest -p no:cacheprovider -q tests/test_share_agent.py tests/test_mcp_server_unit.py tests/test_agent_citation_manifest.py tests/test_share_question.py tests/test_share_index_api.py::test_catalogue_publication_delta_and_source_fence
~~~

下一步需确认所有者 Harness 连接的授权范围。建议沿用 MCP Connector 和现有认证，按对话独立绑定，先验证原生 Word 片段的模型许可、会话日志裁剪与交付前核验。用封存原问验收自主选词、引用复开、撤权和端到端耗时。
