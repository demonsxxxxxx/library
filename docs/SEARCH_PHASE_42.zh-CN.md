# P42 · 私有所有者会话

2027-01-01 · [架构与阶段索引](SEARCH_ARCHITECTURE.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

独立 stdio 会话复用 MCP 分发和私有索引，默认仅定位，由受信宿主明确选择是否允许已授权原生 Word 回读。

## 验收与限制

默认拒绝读文、同一会话重读、来源和权限复核通过。PDF 物理页需要持有现有独占租约的进程。

## 受信宿主启动

所有者专用镜像需要包含 tools/share_agent.py 和 tools/share_owner_stdio.py，运行环境须满足[公盘服务部署要求](../scripts/deploy/private/README.md)。通用构建排除这两个工具文件。每次调查由受信宿主独立运行以下入口。

~~~sh
python -B -m tools.share_owner_stdio
~~~

授权读取当前正文计划内的原生 Word 时由宿主在启动参数中追加 --native-docx。Agent 先用 share_search 传完整原问，再用 share_read 按候选 ID 批读和定位。回执中的 next_start 可续读，next_match 可跳到下一处。保持同一连接完成逐字核验。正文与标识仅用于当前调查。
