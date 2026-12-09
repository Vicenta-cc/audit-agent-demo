# V2 包 C 独立审查记录

基于 App `378c31188bdac2cfc1bb59927c9bb1eb9e8f1547`；Crawler保持 `a36f5f56084ed8a2eb71857f6bc8c8384932f22b`。状态：冻结待双独立复审，不提前进入D。

## 实现范围

6个生产模块：execution_health的窄SQL事务；Admission采集启动和发布前置意图；Ingestion指定写入；Job状态/控制/日志/主页断点；ReportStore指定写入；Pipeline四处领取的既有控制检查。未改变Worker、产品接口、状态枚举、schema或Crawler。模型/文件/子进程不进入重试callback，后置发布结算继续使用原精确版本恢复。

B最小事务wrapper已被单一helper替代，启动未提交证明只在原生BUSY、成功rollback/close后产生；COMMIT未知和清理失败没有证明。取消/失权/预算异常保持控制语义，不延长预算来强制成功。

## 验证

证据根：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。

- c-boundary-final-01：175 passed。
- c-regression-final-02：312 passed，另5 subtests passed；两个最终组主用例去重423，不能直接相加。
- 根代理独立核对17个冻结Python文件SHA256、JUnit与exit0，节点映射c-verified-node-index.json。
- 发布边界14例由独立测试lane编写，旧HEAD的真实SQLite争用失败、当前实现通过；后置结算失败使用真实ReportStore/R31查找/Worker恢复，provider为离线计数替身。
- test_execution_commit_fencing两处观察点由UPDATE改为实际争用发生处BEGIN，保留失权rollback/另一任务心跳断言；test_collection_spawn_fence只给测试Health补有限deadline。最初7失败收据保留，最终完整组选取全部通过。
- B证明测试改由公开collection_launch入口取得证明，新增Job/Ingestion实际争用、未知提交、预算/清理反例。
- AST/编译与diff检查通过；无已配置/安装lint或类型检查工具，未安装或修改共享依赖。

证据完整索引c-verification-index.json，冻结c-frozen-python-sha256.json。离线边界通过不代表D/最终三用户或真实平台验收通过。

## 独立审查

- 代码lane review_c：REQUEST CHANGES；独立验证176 passed。
- 架构lane architecture_c：已确认BLOCK。
- 首轮综合结论：REQUEST CHANGES。

阻断项：上传报告的账户overview投影通过load_immutable_snapshot间接打开额外连接。helper只能证明当前writer的rollback/close，无法把隐藏连接的BUSY正确归属；一层callback调用盘点遗漏了该传递路径。局部绿色测试未覆盖真实upload not_applicable投影，因此未发现。修复限于既有快照读取链传入本次connection、复用解码/冻结校验；新增实际上传投影+非空sections、RunFenceBusy重试、坏identity拒绝及未知COMMIT反例，不能提前到事务外校验或复制第二实现。

## 定点返修验证（待增量双审）

生产返修仅ReportStore：快照读取链接受借用connection，上传校验在当前writer内使用原解码与身份验证；自有读取连接关闭，借用连接由事务持有者关闭。新增真实上传非空sections和projection校验，旧冻结及静态/索引已存为*-before-upload-rework.json。

- c-upload-boundary-red-01：3个反例准确复现隐藏连接。
- c-rework-local-02：89 passed，含上传、冻结/hash、事务、发布和untyped账号绑定变化/反向锁序。
- c-child-rework-01：8 passed，明确分为3个继续成功（normal/ACK过期/短BUSY）和5个安全停止（已提交未Popen、提交确认丢失、取消、失权、持续BUSY预算耗尽）。
- 根代理复核新冻结22个摘要与收据；阶段化主节点累计去重458，最新返修只由对应最新组证明，不声称旧组全量重跑。

原c-child-integration-01的launch_busy失败来自夹具一直持锁到被测函数返回；C同调用等待下它代表永不解除的故障。该原场景保留为预算耗尽反例，新的短故障用独立writer观察原生BUSY后释放，证明同次调用完成、NOT_STARTED=0、4个成功子进程、原controller预算和唯一报告。没有放宽生产预算或增加新恢复分支。

保守停止边界：控制预算耗尽/失权原样传播，不转换为启动重试证明，可能留下待核对状态；不统计为连续性成功。COMMIT未知、清理未知仍不重放。

## 最终结论：APPROVE / CLEAR

- review_c：APPROVE，0未解决问题；独立增量41 passed。
- architecture_c：CLEAR；独立新增upload6+untyped2共8 passed，22/22摘要匹配。
- 两条独立审查确认隐藏连接已消除、原hash/identity校验保留；持续BUSY的预算停止与短争用成功分开计数，未放宽UNKNOWN。
- 综合批准仅限C；后续D与完整三用户仍需各自验收。
