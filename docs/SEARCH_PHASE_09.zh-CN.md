# P9 知识编译的断点恢复与增量失效

2026-12-27 · 基线 64e714c · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [上一阶段](SEARCH_PHASE_08.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

## 交付范围

合成回放工具现在能从上一个已保存批次继续。调用方给出私有存档路径、完整的当前清单和编译规则版本。首次调用 `refresh` 时核对授权、来源、范围、修订、位置与输入指纹，重新校验逐字引文、术语方向和完整文号。每次启动重新签发内存任务，迟到的旧任务会被拒收。只有明确标成合成且获准的片段可以进入原型。[实现](../tools/knowledge_compilation_pilot.py) · [回归](../tests/test_knowledge_compilation_pilot.py)

~~~python
from tools.knowledge_compilation_pilot import CompilationPilot

pilot = CompilationPilot(checkpoint=checkpoint_path)
for job in pilot.refresh(complete_inventory, rules=rules_version):
    pilot.publish(job, synthetic_rows[job.id])
pilot.checkpoint()
~~~

每个批次由一个进程写入。存档保留任务来源、核验过的引文和位置、有效别名和文号、拒收原因。先在同目录写临时文件，同步并关闭后原子替换。换版、删除或撤权在刷新时清理，刷新失败则阻断读取与保存，重试时从上次成功存档重新核对。调用方需要区分已确认撤回和扫描遗漏。存档依赖可信的本地目录，重启仍需遍历完整清单。

## 实测

固定 P8 的 54 份合成材料和六批 DeepSeek 历史输出，核对输入与输出的 SHA-256 后用三个进程按顺序回放。新增模型请求 0 次。

| 条件 | 实际结果 |
| --- | --- |
| 首次编译 | 54 份待处理，核验后存档 16,947 字节 |
| 新进程加载同一清单 | 待处理 0 份。重新保存后逐字节一致 |
| 固定候选和题目，与本次从头回放比较 | 20/20 题的候选排序和三次回读选择一致 |
| 更改一个修订 | 1 份待处理，存档即时保留 53 份，补编后恢复到 54 份 |
| 再次重启并切换规则版本 | 切换前 0 份待处理，切换后 54 份待处理，清空旧关联 |

Windows 故障注入复现了撤权刷新时同步失败，临时文件占用掩盖原始异常。修正后，旧存档字节完整，临时文件清除，失败实例拒绝保存。重试成功后撤权项退出存档，重新授权产生新任务。合成编译测试 41 项通过，Ruff 检查通过。

~~~sh
python -m pytest -q tests/test_knowledge_compilation_pilot.py
python -m ruff check tools/knowledge_compilation_pilot.py tests/test_knowledge_compilation_pilot.py
~~~

## 正式存储待决策

建议在所有者私有索引库内增设片段任务和已核验关联两张表。复用当前来源绑定、有效授权、正文计划、路径和解析版本。每次回写校验任务令牌及实际片段指纹。目录发布、同代变更和已确认撤权时同步使关联失效。用合成库验证掉电重试、迟到回写、同内容多路径、同代换版及撤权后重授。[清单发布](../src/library/share_index/partitions.py) · [正文核对](../src/library/share_index/body.py)

公盘 OCR 能在原件摘要和解析版本相同的情况下改变正文。真实模型输入需要片段级来源证明与单独授权，混合或来源不明的内容限私有定位。真实录入、并发任务和全库规模持久化待验。[访问边界](SEARCH_ARCHITECTURE.zh-CN.md#离线加工)
