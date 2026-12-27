# P13 模型职责清理与重新部署

2026-12-27 · 开发基线 d96abb7 · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [上一阶段](SEARCH_PHASE_12.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

## 模型和工具归属

| 调用方 | 选择与执行方式 | 核验点 |
| --- | --- | --- |
| InnovateX Harness | 根据运行环境配置在线模型，具体型号待定 | 宿主决定工具调用和回答，Library 提供检索、回读与引用核验能力 |
| 上传库 Python Agent | 解析 Library 的 chat 配置及对应备用配置 | 复核默认配置继承、主备切换和 MCP 的实际调用入口 |
| 所有者公盘检索 | 清单、FTS 及本地问句规则 | 搜索返回路径、大小与物理命中页，授权和当前修订校验在结果截断前执行 |
| DeepSeek 离线编译 | 合成材料回放和知识关联验证 | 仅显式启动编译实验时创建任务、关联与触发器 |
| SAG-Wiki 对照 | GPT-6 Luna 在独立对照中承担检索决策 | 专用对话和工作树负责实验，历史结果按实验配置解释 |

## 清理和回归

普通清单启动曾检查编译任务表并重置工作令牌。新增断言复现了仅打开搜索清单就撤销在途任务的行为。恢复操作现在由编译入口在首次使用每个所有者实例时执行，同一实例内并发领取沿用既有事务校验。私有部署构建清单排除合成知识编译、检索评测和 SAG 对照文件。[清单入口](../src/library/share_index/catalogue.py) · [实验入口](../src/library/share_index/knowledge.py) · [回归](../tests/test_share_knowledge.py) · [镜像筛选](../scripts/deploy/private/Dockerfile.dockerignore)

本机使用固定版 WeKnora 测试配置，157 项定向回归通过。覆盖 P12 组合、模型主备、MCP 工具隔离、引用校验、并列短语与跨目录检索。线上参数核对仅记录角色、启用状态与实验别名匹配情况。[配置解析](../src/library/config.py) · [MCP](../src/library/mcp_server.py) · [私有路由](../src/library/api/routes_share_index.py)

## 发布范围

试点通过既有 8091 入口提供服务。按当前部署的四个应用镜像、服务定义和回退流程构建候选。主库使用 PostgreSQL 17，公盘所有者使用私有 SQLite 和无网络的索引容器。上线前核对授权、队列、备份、镜像来源和原件读取。桌面端私有工具接入与真实材料的模型授权另行验收。[发布依据](../scripts/deploy/private/README.md)
