# P38 · 轻量授权复核

2026-12-31 · [架构与阶段索引](SEARCH_ARCHITECTURE.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

在已有私有状态接口上提供 view=authorization。按来源复核当前授权，默认完整状态用于设置页。

## 验收与限制

来源不符、未授权、授权失效与禁用统计查询的回归通过。仍须读前和交付前两次检查。
