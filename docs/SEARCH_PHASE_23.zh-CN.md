# P23 · Harness 私有工具会话隔离验证

2026-12-28 · Library f043dbe 工作树 · InnovateX Harness 68b63b85d6 工作树 · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [P22 工具](SEARCH_PHASE_22.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

## 接入方式

早期联调中，同一条 stdio 连接服务多个会话时，另一会话可以使用先前签发的候选 ID。本次复用 Harness 的 Agent 作用域，每个会话独立挂载一次 MCP Client，关闭时释放作用域。三个会话使用同一工具命名空间和同一份合成索引。

本机采用 Node 24.19.0、Harness 的 MCP Client 0.2.2-rc.5、原生工具执行器和 Python 3.12。按 Harness 的作用域测试惯例，先在声明注入 tools 的 Cordis 插件内创建作用域。每个 MCP Client 在该作用域通过 stdio 启动独立子进程。上游复用点为 packages/core/scope/src/index.ts、packages/mcp/mcp-client/src/index.ts 和 packages/test-support/tool-testkit/src/index.ts。升级时复测工具注册、异常返回和作用域释放。

合成夹具提供两个同内容 Word 条目，模拟所有者配置和授权。Python 进程复用已初始化的目录和正文索引，经进程内 ASGI 调用所有者搜索和状态路由。工具名称、参数和结果通过真实的 MCP 消息传输。工具调用顺序和补搜短语由测试程序指定。[合成材料](../tests/test_share_agent.py#L27) · [工具分发](../src/library/mcp_server.py#L709) · [回读](../tools/share_agent.py#L265) · [所有者搜索](../src/library/api/routes_share_index.py#L294)

## 同库验证

最终一轮发出 14 次工具调用，包括预期的拒绝。两会话并行启动至工具可用合计 8.503 秒，包含测试夹具导入和 SDK 协商。这个时间仅用于本机测试环境的启动诊断。

| 操作 | 调用数 | 实测 |
| --- | ---: | --- |
| 同名会话 A、B 并发启动 | 0 | 各自发现 share_search 和 share_read，全局可见的 Library 工具数为 0 |
| A 完整原问、补搜、批读 | 3 | 首轮 0 个，补搜 2 个，两段各 1,600 字符，均包含两项预期金额 |
| B 借用 A 的 ID、自行搜索、混合批读 | 3 | 两次越界回读均返回 unavailable_candidate，自行搜索取得独立 ID |
| 释放 A，B 继续读 | 1 | A 工具已移除，B 仍可正常回读 |
| 同名重建 C，先用 A 的 ID，再搜再读 | 3 | 旧 ID 被拒，重新搜索后回读成功 |
| 暂停模拟授权，B 回读。恢复后 C 用旧 ID、再搜再读 | 4 | 两次旧 ID 均返回 source_changed，重新搜索后回读成功 |

Harness 会在 MCP 错误文本前加 Error 前缀。宿主应先判断 isError，成功时再解析内容。早期试跑还遇到 SDK 协商多次启动导致合成授权重复插入，以及作用域缺少 tools 注入。最终测试先初始化一次公共夹具，子进程只负责访问和工具分发。

## 下一步

真实接入需确认所有者会话允许交付的内容与当前在线模型路由。拟沿用现有认证、MCP Client 和独立会话绑定。先检查模型可见片段和日志裁剪，再用封存业务原问核验自主选词、引用、复开、撤权及端到端耗时。P22 的 verify 在 Python 宿主内执行，跨进程交付前核验仍需接通。桌面 Connector 管理配置、55 真实身份和模型决策留作下一轮验收。
