# P11 InnovateX Harness 私有检索接入核验

2026-12-27 · Library 基线 e0b1c76 · InnovateX Harness 68b63b85d6 · MCP Connector 1.0.7 · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [上一阶段](SEARCH_PHASE_10.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

## 已验范围

本阶段核对所有者搜索、通用 MCP、引用校验和桌面连接器的现有行为。Library 在本机运行进程内测试。Harness 按本地源码检查工具调用和日志路径。桌面账号的端到端问答、复开与撤权待验。

| 场景 | 观察结果 | 证据 |
| --- | --- | --- |
| 所有者私有搜索 | 合成清单更新后，原问返回新文件的相对路径及大小。错误来源返回 412，响应带 no-store。清空索引后同一句返回空。 | [ASGI 用例](../tests/test_share_index_api.py) · [所有者路由](../src/library/api/routes_share_index.py) |
| 通用 MCP | 本机列出 10 个 Agent 工具、17 个 stdio 工具。两个实验名称均未注册。直接调用 share_search 或 share_read 都返回 INVALID_PARAMS。 | [工具定义与分发](../src/library/mcp_server.py) · [回归](../tests/test_mcp_server_unit.py) |
| 搜索提示当引文 | 仅有物理页提示时，提交对应引文返回 citations_without_source_read。已有成功回读时仍检查逐字引文和页码。 | [引用用例](../tests/test_agent_citation_manifest.py) · [校验器](../src/library/agent/citation_manifest.py) |
| 声明充分却省略引用 | 对校验器直接传入搜索记录和无引文的 sufficient，实测返回空清单和空错误。企业事实回答需要额外检查已读原件与引文。 | [交付调用方](../src/library/agent/runtime.py) |

以下命令共 18 项通过，其中所有者入口用例与 P10 重叠。Ruff 校验通过。合成场景只调用 Library 的进程内接口。

~~~sh
python -m pytest -q tests/test_mcp_server_unit.py tests/test_agent_citation_manifest.py tests/test_share_index_api.py::test_catalogue_publication_delta_and_source_fence
~~~

## 连接器核对

| 本地 Harness 源码 | 行为及影响 |
| --- | --- |
| vendor/mcp-connector/lib/index.js 第 711、6068、6948 行 | 复用 stdio 和工作区 guard。会话映射查找失败时还会按工作路径匹配。私有候选需另行绑定当前会话实例。 |
| packages/mcp/mcp-client/src/tools.ts 第 154 行 | 工具调用发送名称和参数。可信账号、会话归属和访问判定需要宿主与 Library 提供。 |
| packages/core/tools/src/events.ts 第 41、49 行 | tools/post-execute 能拦截或改写，tools/result 用于只读观察。 |
| packages/core/tools/src/batch.ts 第 256 行 | 启用日志时会话保存结果正文、错误信息和元数据。输出裁剪需发生在写入之前，模型可见文本和元数据都要核对。 |

## 接入提案与验收条件

1. 桌面沿用 MCP Connector 和 stdio。所有者私有连接只发现与执行搜索、回读。宿主保存本会话的候选映射。模型获得短期候选 ID 和允许公开的定位提示，路径由所有者界面用于复开。连接变更或会话结束后清除映射。
2. Library 从受信调用上下文核对当前身份、授权、来源、路径与修订。每次批读逐项核验。模型可见原文需要独立的片段来源与授权证明。公盘 OCR 和来源不明的混合文字只参加私有检索。缺少获准原文时返回证据不足和所有者核对入口。
3. 宿主在事实回答交付前检查成功回读记录、引文与物理位置。测试跨会话旧 ID、同名会话重建、混入无效 ID 的批读、同代改版、撤权重授、日志裁剪、缺证和点击复开。引用正确率按实际原件与完整事实条件评分。[已有隔离联调](SEARCH_ARCHITECTURE.zh-CN.md#合成材料联调)

本阶段交付边界回归和接入核验。正式协议及可信身份如何传递需要单独确认。优先完成私有知识表的合成数据验证，再联调账号与工具，最后在所有者授权范围内验证真实问题。
