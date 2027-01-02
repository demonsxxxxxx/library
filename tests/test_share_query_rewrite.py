"""Diagnostic replay of hand-resolved search phrases, not a model benchmark."""
from test_share_agent import add_listing, call, owner, store  # noqa: F401
from test_share_partitions import B

# Synthetic facts with five plausible employee phrasings per fact. The formal
# term is an oracle: no model is called and no generated accuracy is claimed.
CASES = (
    ("材料补正期限", ("打回来了多久再交？", "资料有缺几天内要补？", "返工之后什么时候送回去？", "如果审核没过啥时候重交？", "材料补正期限是多少？")),
    ("报销到账日期", ("垫的钱啥时候能拿到？", "差旅费什么时候打给我？", "我先付的费用哪天退？", "财务何时把款打过来？", "报销到账日期是哪天？")),
    ("工单关闭时限", ("这个单什么时候结束？", "服务请求几天内办完？", "处理完问题要多久销单？", " ticket 最迟啥时候结案？", "工单关闭时限是多少？")),
    ("印章使用审批", ("盖章前要找谁同意？", "用公章得走什么流程？", "签盖公司章谁来批？", "需要在文件上盖印怎么办？", "印章使用审批怎么走？")),
    ("照片上传要求", ("图片要怎么传上去？", "要提交的图像有什么限制？", "拍完照附件怎么放？", "上传照片有什么要求？", "照片上传要求是什么？")),
    ("岗位交接清单", ("换人以前有哪些东西要移交？", "我走之前要把啥交给同事？", "转岗时要给什么资料？", "接手工作需要哪几份材料？", "岗位交接清单有哪些？")),
    ("设备校准周期", ("仪器隔多久要重新标定？", "测量工具下次什么时候校正？", "机器读数多少天检查一次？", "量具何时重新验证精度？", "设备校准周期是多少？")),
    ("样本运输温度", ("运送试样要保多冷？", "快递实验材料能不能常温？", "送检路上要求几度？", "寄实验标本冷链要几度？", "样本运输温度是多少？")),
    ("供应商准入条件", ("新的供货商要满足什么？", "怎么才能成为合格采购对象？", "外部厂商入围需要哪些资质？", "采购合作前要查什么资格？", "供应商准入条件是什么？")),
    ("合同续签通知", ("协议快到期会提醒吗？", "原来的约定要延长怎么告知？", "合约继续合作有什么提醒？", "长期协议期满前谁来催？", "合同续签通知在哪里？")),
    ("采购验收负责人", ("买来东西谁来检查？", "到货后找哪个人签收确认？", "谁负责检查交付的物品？", "物料入库前谁确认合格？", "采购验收负责人是谁？")),
    ("培训合格标准", ("上完课考多少才算过？", "学习测试怎样才算通过？", "员工受训的分数线是啥？", "课程考核达到什么程度？", "培训合格标准是多少？")),
    ("访客登记流程", ("外面的人来公司怎么办手续？", "客人进楼之前要做什么？", "接待来宾该在哪填信息？", "陌生人员进办公区怎样备案？", "访客登记流程是什么？")),
    ("离职权限回收", ("员工走了系统帐号怎么办？", "辞职的人登录资格何时取消？", "不在公司了还能进系统吗？", "有人离开后怎么收回账号？", "离职权限回收是什么？")),
    ("文件归档期限", ("写完的资料多久要存好？", "项目结束后多长时间交档案？", "工作做完啥时候把资料收进来？", "原件啥时候要入库保存？", "文件归档期限是多少？")),
    ("异常上报渠道", ("发现不对劲要跟谁说？", "出了故障找哪里反映？", "有问题通过什么地方反馈？", "遇到不正常的情况怎么汇报？", "异常上报渠道是什么？")),
    ("库存盘点频率", ("仓库东西多久数一次？", "隔多长时间清查存货？", "仓储物料何时核对数量？", "实际货物多长时间对一次账？", "库存盘点频率是多少？")),
    ("车辆预约规则", ("出差用单位的车怎么约？", "想借公车得怎么办？", "公务出行需要车去哪里申请？", "临时用公司汽车要走什么流程？", "车辆预约规则是什么？")),
    ("应急演练计划", ("模拟事故的练习何时安排？", "消防实战练习什么时候做？", "遇到突发情况的训练安排？", "紧急事件预案的实操日程在哪？", "应急演练计划在哪里？")),
    ("会议纪要发布范围", ("开完会写的记录给谁看？", "讨论结果哪些人可以收到？", "会后总结能发给哪些同事？", "会议记录可以分享给什么人？", "会议纪要发布范围是什么？")),
)


async def test_manual_phrase_oracle_paraphrase_recall(owner, store):  # noqa: F811
    session, queries = owner
    paths = [f"active/P2/data/合成原件{i:02}.docx" for i in range(len(CASES))]
    add_listing(store, *paths)
    with store._transaction() as db:
        for index, (path, (formal, _)) in enumerate(zip(paths, CASES, strict=True)):
            digest = f"synthetic-{index}"
            db.execute("INSERT INTO body_content(digest,parser,suffix,text) "
                       "SELECT ?,parser,'.docx',? FROM body_job WHERE path=?",
                       (digest, formal + "。核验值为" + str(index + 11) + "。", B))
            db.execute("INSERT INTO body_job(path,size,modified,parser,status,digest) "
                       "SELECT ?,1234,'1700000000000000123',parser,'ready',? FROM body_job WHERE path=?",
                       (path, digest, B))
    session.allow_docx = lambda path, digest: digest.startswith("synthetic-")
    base3 = base25 = oracle3 = oracle25 = base_calls = oracle_calls = 0
    base_facts = oracle_facts = 0
    for path, (formal, phrasings) in zip(paths, CASES, strict=True):
        all_base = all_oracle = True
        for phrase in phrasings:
            original = "P2 " + phrase.strip()
            queries.clear()
            before = await call(session, "share_search", query=original)
            base_calls += len(queries)
            base = [h["relative_path"] for h in before["hits"]]
            base3 += path in base[:3]
            base25 += path in base
            all_base &= path in base[:3]
            queries.clear()
            after = await call(session, "share_search", query=original, rewrite_terms=[formal])
            oracle_calls += len(queries)
            candidates = [h["relative_path"] for h in after["hits"]]
            oracle3 += path in candidates[:3]
            oracle25 += path in candidates
            all_oracle &= path in candidates[:3]
            assert len(queries) <= 3 and queries[0] == original
        base_facts += all_base
        oracle_facts += all_oracle
    print(f"P45 manual oracle | top3 {base3}/100 -> {oracle3}/100 | "
          f"top25 {base25}/100 -> {oracle25}/100 | all five top3 {base_facts}/20 -> {oracle_facts}/20 | "
          f"search calls {base_calls} -> {oracle_calls}")
    assert oracle3 == oracle25 == 100 and oracle_facts == 20
