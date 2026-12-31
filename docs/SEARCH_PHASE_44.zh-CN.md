# P44 · 私有发布一致性与同步复核

2027-01-01 · [架构](SEARCH_ARCHITECTURE.zh-CN.md) · [入口](SEARCH_PHASE_42.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

## 发布清单

运行时代码以 e170b7f 为准。先前分次更新时，宿主 JavaScript 文件仍是旧版本。公盘容器使用 Python stdio，桌面端需要与它配套的错误处理和旧证据清除逻辑。交付前分别核对两端源码。

基线为 f3849a3 的 R5 私有镜像。用 git archive 从干净发布提交提取 src 与 tools 的变更文件，保留原目录结构。该范围共有 12 个运行文件，其中 src 8 个，tools 4 个。源码包由校验过的提交产生，构建上下文只放清单中的代码和最小 Dockerfile。沿用既有私有镜像的工作目录和运行身份。

```dockerfile
ARG BASE
FROM ${BASE}
ARG REVISION
LABEL org.opencontainers.image.revision="${REVISION}"
COPY src/ ./src/
COPY tools/ ./tools/
```

这个增量构建方式仅用于具备已有 R5 环境的所有者镜像。通用应用构建继续使用原有忽略清单。两端应核对 [Python 适配器](../tools/share_agent.py)、[stdio 入口](../tools/share_owner_stdio.py)、[宿主](../tools/share_agent_host.mjs) 和 [PDF 工具](../tools/share_pdf_revision.py)。后续若基线或运行时升级，重新检查新增、删除及重命名，按实际依赖选择镜像。

## 实测与限制

发布代码在 Windows 回归通过 513 项，2 项受平台限制跳过，Node 宿主 16 项通过。独立 Linux 环境复核信号分类和文件描述符行为。公盘工具在同步前后连续接受 12 次搜索和回读，11 次直接成功，1 次遇到 source_changed，随后重新搜索成功。旧候选继续失效。

每次换版都由 Agent 按原问重新搜索，重新选读并复核引用。宿主清除旧证据。同步时的单次采样不能用于估计长期可用率。线上切换按既有权限、冷备、运行环境与只读健康检查执行。机器标识和恢复信息留在受保护的运行记录中。
