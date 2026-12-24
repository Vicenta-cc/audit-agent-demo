# V2 最终独立复审

结论：**APPROVE；Architectural Status: CLEAR。** 本轮V2隔离实施及六组夹具全链路验收已完成，无未解决确认缺陷。此结论不代表真实外部业务验收或部署批准。

审查固定生产修复 `d7906a3dc62f3b0cd322b98924eb8798c76c1b93`，最终测试源 `8531e04aa82b0d03664e2af1826dc9ce5b840477`、配套Crawler `a36f5f56084ed8a2eb71857f6bc8c8384932f22b`。两个独立lane从干净上下文开始审查，未用作者或主审结论代替；A—D承接已批准的逐包审查，新增清理与测试修正另行增量审查。54个App及4个Crawler修改Python文件逐项摘要/AST核验，生产在清理修复后未再变化。

## 两条最终独立结论

| Lane | 独立核验 | 最终结论 |
|---|---|---|
| code-reviewer | 58文件冻结、清理边界、测试夹具影响；第17轮四个passed及第18轮两个passed原JUnit/收据；独立只读SQL重查17报告/会话/generation绑定与UNKNOWN终态 | APPROVE；0个未解决确认缺陷 |
| architect | 模块及取消/收尾调用链、来源选择、18个Run跨库身份、原UNKNOWN不重放、资源租约/限速与记录进程退出 | CLEAR；无新增确定架构阻断 |

最终证据明确采用第17轮 `round1/round2/round3/rotation` 和第18轮 `unknown/slow`。第17轮整批退出1，失败UNKNOWN保持失败；第18轮2项通过、退出0。两个来源之间只移动真实API导入时机，全部其余AST和生产摘要不变。独立复审核验导入期间的私有DB隔离、实际服务初始化及未触发ASGI启动生命周期，确认四个已过case不依赖该控制入口，允许4+2来源，不假称同一整批通过。

## 原 HIGH 的闭环与证据限度

首轮 `final-six-groups-15` 正常第二轮真实浏览器graceful close后，`_stop_probe_process_group` 抛出PermissionError，进而保留账号原操作并等待。此安全停等正确，但当时未达到三用户连续完成门槛，故原最终审查为REQUEST CHANGES/BLOCK。

清理函数与 `f1780da` 相同，信号调用可追溯到 `5a81f41b`，graceful close到 `c186cb8c`。追加授权后，固定基线/候选的有界真实浏览器对照共16个session通过但未复现原异常；独立原生进程组反例在基线和修复前候选确实重现仅Z成员组的EPERM。原事件没有当时完整errno/成员快照，不能据此唯一解释其操作系统成因。

`d7906a3`只原地调整原 `_stop_probe_process_group`：确认leader已退出且原组没有活成员时不发多余信号；TERM/KILL遇权限异常后重新取得同样证明才接受结束。活leader/后代、真实权限拒绝或观察失败仍失败。继续使用原PGID检查、Profile锁与资源FD，不扩张信号权限、不新增恢复状态或通用重试。owner-only清理仍不发信号，UNKNOWN不重放。

新原生反例先红后绿，13项新回归、87项清理边界、36项启动/续期/评论Route回归及独立36项回归通过；重叠项不累加。macOS临时目录别名测试在匹配其原断言的私有目录另验通过，旧夹具失败原样保留。实际六组正常/换号/慢速均发布，UNKNOWN安全隔离及资源收尾通过，足以在本次有限范围关闭原交付HIGH。完整过程见[浏览器清理记录](comment-media-v2-browser-drain.md)。

最强反方仍是“确定性僵尸组反例不能证明原偶发事件的唯一原因，PGID观察不能证明任意逃逸的整棵进程树”。该限制保留；当前补丁未削弱原Profile/FD防线，额外扩大进程生命周期设计缺乏本轮必要性。

## 六组与唯一报告核验

- 18次执行：17个PUBLISHED，1个UNKNOWN安全等待后由合成owner正式停止。正常三轮共9个发布；换号及慢速各3个；UNKNOWN组另外2个用户发布。
- 17个已发布结果包含34帖、102条评论、68个评论媒体附件、17个正文图像、17个带音轨视频及ASR、34帧/17拼图。17个唯一可见版本分别绑定原Run/generation/version/owner/snapshot/hash/Admission/报告会话锚点；没有存储恢复造成的重复绑定。
- UNKNOWN在60.0966秒及等待期间2次真实心跳后正式停止；原3次READ、2 settled/1 pending、一小时预算与账号pending保持不变。最终SQL为Run `FAILED/cancelled`、Admission `RELEASED/CANCELLED/DONE`、Job三态 `stopped`。Worker返回对象仍为中间的INTERRUPTED，不能当成最终持久化状态，也不能把正式停止称为自动恢复。
- 所有18个执行均观察到真实30秒周期心跳，共47次；六组出口峰值2、568/568 scope token释放、SQL请求/授权进程lease及活跃Route为0。全局最短间隔2.008751秒，新账号最短9.009172秒。物理出口等待计数均0，容量等待后继续由另列专项回归证明。
- 35个必需浏览器helper、34次必需媒体ffmpeg成功。17次可选scene提取失败由原cv2回退，未虚报该可选路径通过。架构lane只读检查时六组记录的1,449个进程PID均已不存在。

## 测试修正也经过独立审查

第16轮测试漏识别账号保护包装后的UNKNOWN原因。补充识别时同时验证精确attempt/消费身份、无结果且已drained诊断、Route ended与原始异常链，防止把同名清理失败算作预期UNKNOWN。独立复审纠正了初版 `task_cancelled` 终态假设：本路径实际先中断，再由scheduler在新的执行锁下写入 `FAILED/cancelled`，最终断言以完整持久化组合为准。

第17轮测试晚导入API，默认资源库与已替换账号库不一致，M3保护正确拒绝。仅将真实API导入移动到私有fixture覆写前，复用已有测试方式；未替换保护、未启动服务器。上述修正均只在测试文件，分别双审后冻结；第15/16/17轮原始失败收据和未结算测试现场保留，没有清pending。

## 保留与延期边界

A—D的晚签发Route、精确启动拒绝证明、同账号等待、窄SQL事务恢复和provider/持久化分界可以保留。续期与移除renew RLock不回退；入口/出口IP、账号/Profile互斥、claim/CAS、取消与UNKNOWN规则保持。SQL重试限定确定未提交且回滚关闭的原生BUSY，不重放模型、文件、Popen或跨Store整体操作。

原V2延期的跨库resume重构、非初筛长borrow收缩、数据库迁移、历史pending批量处理和新增等待UI继续延期。真实外部平台、出口探针、模型/ASR业务使用确定性夹具；真实执行的是本机浏览器、媒体处理、Worker和SQL。本轮未验证空库首次并发迁移、Linux真实浏览器或Windows兼容性，没有部署、重启、真实账号或历史任务操作。后续真实业务验收需要另行授权，不能从本轮PASS推导已经完成。

## 证据索引

根目录：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。

- `final-six-groups-combined-bindings.json`：主审只读跨库核验与精确case来源、receipt/JUnit摘要。
- `final-six-group-combined-metrics.{json,md}`、`final-six-group-artifact-index.json`：媒体、provider、心跳、限速、资源及122个证据文件摘要。
- `final-six17-frozen-python.json`、`final-six18-frozen-python.json`、`final-combined-freeze-verification.json`：源码冻结与文档归档前的58文件一致性核验。
- `drain-verification-index.json`、`drain-scope-delta-verification.json`：局部红绿、回归与生产改动范围。
- `final-six16-unknown-observer-gap-before.json`、`final-six17-api-import-failure.json`：测试失败现场，不计通过。
- `final-browser-drain-blocker.json`及第15轮收据：原阻断保留；历史首轮审查全文亦保存在App提交`e90a7e7`。

各组原命令和局限见[最终验收记录](comment-media-v2-final-acceptance.md)，逐包结论见[实施记录](comment-media-v2-execution.md)。
