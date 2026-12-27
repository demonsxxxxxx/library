# P12 所有者私有索引的知识存储与增量验收

2026-12-27 · 基线 6b4e161 · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [上一阶段](SEARCH_PHASE_11.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

## 数据库分工

12 月 27 日对试点实例做了两项只读核验。主 API 通过已有数据库引擎打开只读事务，服务端报告 PostgreSQL 17，上传文件和目录项表可见。公盘索引进程处于独立网络命名空间，网络模式为 none。进程启用内存保护后，以只读连接确认本地 SQLite 3.46.1 中的来源绑定、清单、正文计划、路径作业、正文、FTS 和授权表。线上表清单核验时，P12 两表尚待部署。[主库引擎](../src/library/db/engine.py) · [私有入口](../src/library/api/routes_share_index.py) · [索引位置](../src/library/share_index/store.py)

| 数据 | 当前归属 | 本阶段处理 |
| --- | --- | --- |
| 主应用、上传文件和目录项 | PostgreSQL 17 | 沿用应用数据库和已有访问控制 |
| 所有者公盘清单、正文、FTS、授权 | 私有进程内的 index.sqlite3 | 复用当前发布与读取事务 |
| 公盘知识任务和核验关联 | 同一私有索引的两张新表 | 显式初始化，当前在隔离合成库验收 |

同库保存让来源变更和旧知识失效一起提交，任一步失败时整笔回滚。把知识单独放到主库需要额外的跨库同步、授权撤回和失败重放机制。若后续决定由多个进程共享公盘索引，再评估清单、授权、全文检索和知识表整体迁移到独立隔离的 PostgreSQL 存储。验收重点包括相同授权范围、中文短语排序、同代变更、撤权生效时点与并发读写时延。

## 实现与调用

- `knowledge_task` 保存片段身份、相对路径、适用范围、主体、标题、修订、解析版本、原文区间、规则、输入指纹、领取令牌及到期时间。按文件传入完整片段清单，逐条核对正文中的唯一位置，未变化的条目可复用。此次入口面向可信的合成清单。
- `knowledge_link` 保存经逐字和方向核验的别名或外部文号，按来源任务关联原件定位。引文位置使用当前归档正文的字符起点和长度，查询返回来源、修订和位置。别名歧义保留全部来源。文号是待追溯线索，目标仍需按当前权限核实。[两表实现](../src/library/share_index/knowledge.py) · [共享核验规则](../src/library/share_index/knowledge_clues.py)
- 领取与发布各使用短写事务。领取后释放写锁，回写时核对令牌、时限、来源、计划、解析版本、当前清单、正文及片段指纹。已领取任务超时后可重领。原型和两表共用同一套片段与引文校验。[P9 回放工具](../tools/knowledge_compilation_pilot.py)

~~~python
from library.share_index.knowledge import KnowledgeIndex

index = KnowledgeIndex(catalogue.bodies, rules=rules_version)
for path, fragments in synthetic_inventory.items():
    index.refresh(path, fragments)
while jobs := index.claim(limit=9):
    for job in jobs:
        index.publish(job, synthetic_rows[job.id])
hints = index.links(scope, subject, term)
~~~

此示例由测试调用方显式创建。真实接入仍需可信片段来源和模型授权，当前仅接受允许使用的合成片段。既有 OCR 合并文字留在私有定位链路。来源未知、混合或原生真实资料均排除在本轮输入外。公开检索入口继续使用 P10 的候选逻辑。

## 失效与恢复

| 事件 | 实际行为 |
| --- | --- |
| 全量发布或同代增量 | 按发布事务的变化清单清掉受影响的知识任务和关联。失败回滚，两条路径共用正文时保留仍有效的路径。 |
| OCR 更新正文 | 复用正文替换事务，按摘要、解析版本和格式清掉所有对应关联。已补文 PDF 再次入队时拒绝。 |
| 临时保留授权或暂停 | 暂时隐藏结果、停止领取、释放在途令牌。相同授权恢复时沿用已核验关联。 |
| 撤权、凭据重新保存、清空或计划变化 | 清理受影响任务和关联。显式片段拒绝先独立提交，避免其他片段格式错误时恢复旧权限。 |
| 进程重新启动 | 所有者取得索引进程锁、打开清单时释放旧领取令牌。普通工作者复用既有清单连接入口。 |

首次测试复现了开启 SQLite 递归触发器后，原有授权重存语句会先删除授权行，导致同一授权恢复时误清关联。改为按现有唯一键更新授权，保留来源、运行 ID 和扫描阶段条件。回归覆盖两次连续保留与恢复、改变授权、晚到的旧任务和清单发布失败。[授权保存](../src/library/share_index/store.py) · [所有者启动](../src/library/share_index/catalogue.py) · [生命周期回归](../tests/test_share_knowledge_lifecycle.py)

## 验收结果

- 复用 P8 已固定摘要的 54 份合成材料及六批 DeepSeek 历史输出，得到四条别名和四条文号。54 份输出的引文、相对位置、别名、文号和拒绝原因均与内存回放一致，八条关联均能按来源重定位。清单原样重放新增 0 个任务，改一份标题产生 1 个任务，更换规则并逐文件刷新产生 54 个任务，旧关联剩余 0 条。SQLite 完整性检查通过。新增模型调用 0 次。[P8 数据说明](SEARCH_PHASE_08.zh-CN.md)
- Windows、Python 3.12.13、SQLite 3.53.1 内存库，500,001 条文件路径。单条关联查询原计划先扫描已发布整代清单，三次 79.734–83.862 ms。改为从术语、任务、路径作业进入，按代次和路径查主键，三次 0.043–0.923 ms。定向用例检查领取、发布、查询三条 SQL 的执行计划。[回归](../tests/test_share_knowledge.py)
- 另用相同路径规模及 50,001 个合成任务、50,001 条关联检查选择性。1,001 条同词记录中按主体筛出一条。收集数据库统计前后各四次为 2.254–3.491 ms。该组通过 SQL 填充规模数据，计时覆盖一次精确关联查询。真实文档编译、磁盘冷读、并发同步、完整搜索与问答时延待验。
- 115 项定向测试通过，其中 P12 新增 19 项。扩展用例首次缺少 WeKnora 测试路径，五项接口用例返回 503。配置既有 WeKnora v0.9.1 源码和解释器后同组通过。P10 记录的 Word 解析环境问题仍需用完整环境验收。Ruff 通过。[测试环境](SEARCH_ACCEPTANCE.md#verify-the-private-catalogue-separately)

~~~sh
python -m pytest -q tests/test_share_knowledge.py tests/test_share_knowledge_lifecycle.py tests/test_knowledge_compilation_pilot.py tests/test_share_partitions.py \
    tests/test_share_index_versioning.py::test_saved_access_cannot_cross_index_modes tests/test_share_index_api.py::test_catalogue_publication_delta_and_source_fence tests/test_share_question.py \
    tests/test_share_body.py::test_question_scopes_paths_and_bodies_before_limit tests/test_share_body.py::test_body_search_probes_current_paths_after_fts \
    tests/test_share_index_api.py::test_failed_initial_auth_never_persists_and_failed_update_blocks_old tests/test_share_index_api.py::test_revoke_during_connect_cannot_reactivate_after_late_ready tests/test_share_index_api.py::test_unattended_refresh_rechecks_policy_before_decryption \
    tests/test_share_index_api.py::test_source_change_drops_previous_secret_and_results tests/test_share_index_api.py::test_scheduled_refresh_does_not_require_an_open_page tests/test_share_index_api.py::test_catalogue_change_restarts_once_with_same_deadline \
    tests/test_share_index_versioning.py::test_restart_marks_run_interrupted_without_clearing_index tests/test_share_index_versioning.py::test_source_rebinding_and_clear_fence_old_publication
~~~

## 后续验证

跨进程工作者与所有者进程应复用同一份已批准的编译规则和受信清单。连续同步会释放未完成领取，实际试点需测重试和等待成本。并行 SAG-Wiki 对照分支的首轮结果来自固定上游快速搜索 SQL，使用模拟分词与合成索引。三次回读集齐材料 11/17，P8 编译配对 15/17。下一轮需要原生分词、获准的 SAG2 决策环境以及独立题源，继续按同一回读预算比较必要证据和回答引用。
