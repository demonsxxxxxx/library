# P17 · 读取已有主题，增量归并带出处的合成证据

2026-12-27 · 原树基线 `f043dbe` · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [P16 原始口径](SEARCH_PHASE_16.zh-CN.md) · [变更记录](../CHANGELOG.md#unreleased)

## 结论

同一批 45 份合成回执上，跨文档主题由 3 个增至 8 个，覆盖 14 份原件，原有 3 组均保留。8 个跨文档主题都包含需要核对的不同表述。现阶段适合用主题定位待查原件，效力裁决和三读排序收益还需要单独验证。

P16 真实文种导航的基线为 24/40 可读、13/25 集齐历史条件、9 题存在多版歧义。P16 的 17/17 来自合成开发题、冻结排名和原件分支选择。P17 测的是主题归并。模型最终推理与备用路由的企业内网授权待核，P17 全程离线，真实资料模型调用 0 次，真实问题的 Wiki 增益待测。

## 上游依据与复用边界

应用内 Browser 打开 WeKnora 和 Karpathy 原文时返回 `The browser access host is unavailable`。以下 WeKnora 和 LLM Wiki 采用既有固定版本核验记录，浏览器恢复后需复核在线版本及授权。RAGFlow 使用本地上游快照直接核对 Go 实现、测试与许可。

- **WeKnora**。2026-12-19 快照 `3b7f18c` 的主项目为 MIT，第三方组件另计。摄取时把模型局部引用映射回真实片段，删除时撤回贡献，冲突与过期单独登记。P17 复用 Library 现成的票据、原句唯一定位和撤回校验，按这些行为验收。整套 Wiki 服务涉及 Go、数据库、Redis、后台任务及模型。当前解析基线为独立的 DocReader v0.9.1。[来源映射](https://github.com/Tencent/WeKnora/blob/3b7f18c988802a65b27a2dbecc6df4bb3122e087/internal/application/service/wiki_ingest_cite.go#L336) · [删除](https://github.com/Tencent/WeKnora/blob/3b7f18c988802a65b27a2dbecc6df4bb3122e087/internal/application/service/wiki_ingest.go#L206) · [问题登记](https://github.com/Tencent/WeKnora/blob/3b7f18c988802a65b27a2dbecc6df4bb3122e087/internal/agent/tools/wiki_flag_issue.go#L45) · [许可](https://github.com/Tencent/WeKnora/blob/3b7f18c988802a65b27a2dbecc6df4bb3122e087/LICENSE) · [部署](https://github.com/Tencent/WeKnora/blob/3b7f18c988802a65b27a2dbecc6df4bb3122e087/docker-compose.yml)
- **LLM Wiki**。Karpathy 2026-04-05 的个人方案强调读原件和既有页面、更新导航索引、记录变更和检查矛盾。P17 采用读旧主题、更新后逐项检查的工作方式。Gist 的代码移植授权待核，使用范围限于设计思路。[原案](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)
- **RAGFlow v1.1.0**。本地快照 `43ee1ef` 为 Apache-2.0。读取已归并页和启用文档，按稳定 slug 合并，取证据并集，逐文档记录贡献差异。路径选择先比较独立原件数，再比较片段数、贡献数和规范键。P17 在 Python 内存实验里复用这些算法规则，复用 P16 来源模型和文号解析器，直接移植的上游源码为 0 行。上游升级要复核 slug、来源字段、页签名和撤回语义。直接引入上游代码时另核许可声明与 NOTICE。[读旧页](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/ingestion/knowledge_compile/reader.go#L422) · [身份与合并](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/ingestion/knowledge_compile/topic_merge.go#L88) · [标题支持数](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/ingestion/knowledge_compile/wiki_merge.go#L50) · [上游用例](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/ingestion/knowledge_compile/wiki_merge_test.go#L39) · [贡献差异](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/ingestion/knowledge_compile/wiki_contribution.go#L276) · [许可](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/LICENSE)

## 实验的运行方式

1. `WikiPilot.refresh` 接收完整的合成可见清单。原件绑定、正文、修订、规则指纹相同的片段沿用回执。变更只对待编译片段发票。按授权范围和主体分开管理主题、术语与文号。同名异项目分别归档。[来源绑定](../src/library/share_index/knowledge_clues.py) · [编译入口](../tools/llm_wiki_pilot.py)
2. `topics(scope, subject)` 列出当前主题，`read_topic(scope, subject, key)` 读取已有主题及其逐条证据。`publish` 整批核对一张票中的所有引文，在旧贡献上加入新出处。每条证据保留原题、原件、片段、修订、定位符、摘录及补齐上下文的原句和两组字符区间。相同回执内重复条目去重，独立原件各自保留，重复交票显式拒绝。
3. P16 回执仅给标题和引文。此处自定的主题键先规范空格，对至少六个汉字的词干收拢有限的标题尾词，如“依据”“清单”“时限”。另一条规则要求当前授权原句明确登记术语，标题以术语起头且引文有对应的完整引号或句首限定。登记晚到时重查对应标题，撤回后从有效贡献重建。两条规则都只产生导航关联。登记条件、六字阈值及尾词表属于开发集假设，可能误合宽泛同名概念或漏掉短词、换序和近义关系。
4. 标题按独立原件、片段、引文条目数及标题字序选择。原句有差异或带有风险标记时并列展示，提示核对效力。草案标记来自原件标题及当前可见片段。草案的废止声明仅供复核，明确废止、同号多件、混合修订等会影响文号跳转。生效表述、过渡例外仅作提示。单个草稿词可能使整份原件进入待核，按具体日期、地区及条款判断哪版适用仍需回读。[文号判断](../tools/wiki_evidence.py) · [效力与撤权用例](../tests/test_wiki_topic_merge.py)

当前状态保存在单写者进程内。新回执增量追加，新增术语会扫描本主体标题，全量清单刷新会重建可见索引。调用方持有的历史快照只反映当时状态，复用时需重新读当前主题。重启恢复、并发写入、全库耗时与内存规模均待验。DeepSeek 仅提供 P16 冻结合成回执，模型读取旧页后生成新回执的闭环待验。

## 同批对照与复核

从 P16 只提取六组 `result.rows`。保留 45 个合成 ID、每条标题及引文，按原顺序拼接同一来源的引文作为测试片段。94 条原句与 P16 合成样页按来源逐条相符。12 份样页的第一条引文前还有文头，本次区间与修订只指向合成引文片段。原件全文、文头文号和物理页引用需使用原始归档另验。[冻结材料](../tests/fixtures/wiki_p17.json) · [回放和判定](../tests/test_wiki_topic_merge.py)

| 指标 | P16 同主体标题相等 | P17 归并 |
| --- | ---: | ---: |
| 主题总数 | 85 | 79 |
| 涉及至少两份原件的主题 | 3 | 8 |
| 跨文档主题涉及的独立原件 | 6 | 14 |
| 逐条保留原始引文 | 94/94 | 94/94 |
| 11 对应关联样例中同主题的对数 | 3 | 8 |
| 12 对应分开样例中误合的对数 | 0 | 0 |

另将 `git show f043dbe:tools/llm_wiki_pilot.py` 的原版与工作树版在内存分别运行，逐页按标题统计独立原件并比对来源与引文，复现表中前四行。正负对根据本批业务动作人工选择，属于开发回归。全体主题中 16 个提示待核，含分述不同条件的互补证据。8 个跨文档主题共有 19 条引文。

- 仅收拢标题尾词时为 81 个主题、6 个跨文档主题，新增 A02–A03、B03–B04、D02–D03。再使用有效登记术语增加 B05–B06、B12–B13。相同主体内两份文件出现在同一个主题才计为关联，间接路径单独看待。
- 漏合为 A01–A03 跨版本适用、B08–B09 试行与正式规则、C02–C08 执行档位与拟调整。A02 同时连接两个主题，保留两种适用口径。后续应核对原件中的生效日期、旧单条件、审批状态和适用对象，避免沿相似标题连续扩张。
- 复现并修正草案阻断正式引用、否定的登记语句建立关联、术语尾词造成导入顺序差异。完整正序、逆序及重复清单结果逐项一致，重复清单产生 0 张新票。另测同名异项目、独立授权范围、旧票晚到、修订替换、撤权后旧关联消失、原件多片段及标题票数。

P16 回执 SHA-256 为 `a9448fca53e162adafb1b136dc26e055f60b15a6d0db5b6d1b5d1b7436ff2b28`。仓库合成夹具以 LF 计算为 `c6034e9a5ddce8fa6c2d2f13b5f14c323a9744c208b0c4e57fe77bddb292480e`。以下命令在仓库根目录使用已有开发环境运行。Python 3.12.13、pytest 9.2.0，103 项通过。Ruff 检查与格式验证通过。测试数据只在内存，pytest 的异步 fixture 默认作用域有现有弃用提示。

```powershell
python -B -X utf8 -m pytest -p no:cacheprovider --noconftest -q -s tests/test_llm_wiki_pilot.py tests/test_wiki_navigation.py tests/test_wiki_evidence.py tests/test_wiki_topic_merge.py tests/test_share_question.py tests/test_agent_citation_manifest.py
python -B -m ruff check --no-cache tools/llm_wiki_pilot.py tests/test_wiki_topic_merge.py
python -B -m ruff format --check --no-cache tools/llm_wiki_pilot.py tests/test_wiki_topic_merge.py
```

两张改动的流程图通过本地 Mermaid 11.17.2 的 flowchart 语法解析。节点和连线采用计数回调。完整渲染依赖的 jsdom 加载时报告 `Cannot find module 'punycode/'`，相关包清单读取返回 `Permission denied`。图面布局待在可用的 Markdown 渲染环境核对。

## InnovateX Harness 回读缺口和下一次验收

本地使用现有引用校验器和模拟历史验证四种结果。只有主题页时触发 `citations_without_source_read`，回读内容不同触发 `citation_quote_not_found`，位置错误触发 `citation_page_not_verified`。成功模拟读取且引文、页码一致时生成来源为 `read_files` 的引用。实际私有连接与原件复开待验。[校验器](../src/library/agent/citation_manifest.py) · [私有入口核验](SEARCH_PHASE_11.zh-CN.md)

1. 由宿主将候选绑定当前账号、工作区和会话实例。私有回读逐项复查授权、来源代次、修订和原件位置。只向获准通道交付有来源证明的片段，公盘 OCR 及混合补文限私有定位。模型和日志可见内容都要在交付前核对。在线模型由 InnovateX 环境配置，Luna 用于 SAG 对照。
2. 下一次先取 P16 的 9 道多版本歧义逐题核对效力条件，再冻结新文档族和真实原问。用同一可见快照、初排前五、三读预算和同一在线配置对照 P16 原有导航与 P17 辅助选读。记录集齐、版本与阶段、实际回答、引文可复开、缺证拒答、延迟及推理成本。撤权、会话重建或同代改版后单独复测旧候选。
