# V2 最终隔离验收记录

状态：**六组隔离验收 PASS；代码最终复审 APPROVE，架构最终复审 CLEAR。** A → B → C → D 已顺序提交并分别双独立审查通过。首轮浏览器清理阻断及后续测试夹具失败均保留，当前通过集合明确为第17轮四组和第18轮两组，不能将第17轮整批写成成功。

生产修复冻结为 App `d7906a3dc62f3b0cd322b98924eb8798c76c1b93`；四组测试源为 `ab36d2f1b4ed9ff8a6b7843582850c1b3ec78cbb`，两组测试源为 `8531e04aa82b0d03664e2af1826dc9ce5b840477`，两者仅API导入时序不同；Crawler 均为 `a36f5f56084ed8a2eb71857f6bc8c8384932f22b`。验收根：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。

## 授权与边界

- 使用合成用户、私有测试账号、临时数据库及专用输出/Profile；不操作真实账号、历史任务或现有服务，不部署或重启。
- 用户已补充允许真实浏览器。本机固定 Camoufox 资源只读复用，独立 Profile 启停；不修改共享依赖。
- 外部平台和模型/ASR响应为明确替身，实际权限、进程、事务、媒体处理与发布路径保留。即使隔离验收通过，也不称为真实平台/模型业务交付。
- 按用户确认保留基线已有失败恢复、新调查轮次与版本/归档操作，不新增已发布同任务的新版本入口。

## 已完成保留能力回归

| 收据目录 | 结果 | 覆盖与限制 |
|---|---|---|
| `final-preservation-01` | 426 passed | 主页/单帖/普通采集、上传、真实媒体处理、HEIC/GIF、ASR降级、用户控制、冻结报告、草稿/来源/临时规则及既有报告恢复。 |
| `final-safety-contracts-01` | 121 passed | 续期、并发CAS、失权拒绝、IP/Route、容量与账号调度、等待预算、评论媒体门禁。 |
| `final-transaction-matrix-01` | 177 passed | 下表所列 SQL / 持久化窗口及安全反例；不代替三用户整体验收。 |
| `final-paired-protocol-01` | Crawler 62 passed | 配套 startup rejection、request authority、read result 协议。 |
| `final-startup-helper-regression-01` | 14 passed | 最终测试 helper 冻结后完整重跑共享真实子进程协议回归。 |
| `final-code-review-boundaries-01` | 125 passed | 代码审查 lane 独立执行的边界回归，与其他组存在覆盖重叠。 |
| `final-architecture-combination-01` | 67 passed | 架构审查 lane 独立执行的组合回归，与其他组存在覆盖重叠。 |
| `final-frontend-05` | 51 passed | 前端逻辑/SSR；不代表浏览器视觉验收。 |
| `final-frontend-02` | typecheck 退出0 | 仅此子命令通过；同目录原逻辑/构建失败不能计为通过。 |
| `final-frontend-03` | build 退出0 | 原CSS由Vite实际构建；同目录逻辑测试尚有加载器失败。 |
| `browser-resource-preflight` | 退出0 | Camoufox SDK0.5.8、Playwright1.62.0、浏览器156.0.1-beta.39及指纹模型核验；真实私有浏览器启动、about:blank脚本执行和关闭。 |

前端产品和原测试共329个文件与固定源一致，且产品自 `f1780da` 无变化，摘要见 `final-frontend-source-verification.json`。测试与依赖复制到验收私有目录；未改源码或共享依赖。当前Playwright加载器默认将JSX编成组件测试对象，不能直接交React SSR；最终使用与项目配置一致的TypeScript `ReactJSX` 编译，并为纯逻辑测试提供CSS模块加载钩子。原断言全部保留，早期加载器失败和临时试验收据全部留存，不计通过。样式另由原Vite构建验证。

## SQL 故障矩阵映射

以下均在 `final-transaction-matrix-01` 重跑。实际 SQLite writer/read-lock 争用与故意模拟的“已提交但确认丢失”、rollback/close 失败分别保留；不能把所有注入称作系统自然故障。

| 窗口 | 测试文件 | 核验内容 |
|---|---|---|
| prepare / 原等待预算 | `test_collection_mutation_busy.py` | 独立 writer 阻塞释放、原 token/payload/预算、无重复成功 READ。 |
| 启动记账 | `test_collection_launch_proof.py` | 真 BUSY 后回滚关闭；精确 attempt/Route/claim/Popen 证明；COMMIT 未知不重试。 |
| 审核领取 | `test_analysis_claim_retry.py` | Run/目标 writer 释放、互斥锁释放、重查 claim/取消/分析上限。 |
| 结果与完成标记 | `test_ingestion_transaction_boundary.py` | result/content/task_content 真争用及提交确认丢失边界。 |
| Job 状态与控制 | `test_job_transaction_boundary.py` | update/control/log/checkpoint，目标或 Run 争用，提交未知不重放。 |
| generation/快照/报告发布 | `test_reporting_transactions.py` | 九个写入口的真实 Run fence 争用、同一 writer、仅 SQL 重试和一次提交。 |
| provider/model-step/事件 | `test_report_persistence_boundary.py`、`test_report_event_retry.py` | 真实目标锁及反向锁顺序；SQL 恢复不重发 provider；保存异常不伪装模型失败。 |
| 发布意图/后置结算 | `test_publication_transaction_boundary.py` | 原准入与版本、取消/换 claim、原生 BEGIN/COMMIT BUSY 和已发布版本精确收尾。 |
| checkpoint | `test_report_checkpoint_boundary.py` | 真 SqliteSaver 两个窗口各三种故障；未发布 STARTED 不自动重放，已发布只认原版本。 |
| 上传快照身份 | `test_report_upload_transaction_boundary.py` | 沿原调用链借用当前 writer、非空真实上传投影；不得隐藏另开连接。 |

## 三用户六组最终结果

每组均为3个真实Worker进程、3个合成用户及私有账号，实际30秒后台心跳。第17轮只选JUnit明确通过的正常三轮及合法换号；第18轮 `-k 'unknown or slow' -x` 为2 passed、5 deselected、退出0。两个固定来源间生产代码未变，AST证明测试只移动真实API导入时机；两个独立lane批准该影响隔离。第17轮失败UNKNOWN及其两份发布结果不计入最终集合。

| 组 | 收据来源 | 发布结果 | 各Worker周期心跳数 | 实际HTTP全局最短间隔 | 实际账号最短间隔 | scope token释放 |
|---|---|---|---|---|---|---|
| 正常第一轮 | `final-six-groups-17` | 3/3 | 2/3/2 | 2.014秒 | 3.012秒 | 96/96 |
| 正常第二轮 | 同上 | 3/3 | 2/3/2 | 2.008秒 | 3.013秒 | 96/96 |
| 正常第三轮 | 同上 | 3/3 | 2/2/3 | 2.008秒 | 3.021秒 | 96/96 |
| 合法换号 | 同上 | 3/3 | 2/3/2 | 2.014秒 | 3.029秒 | 100/100 |
| UNKNOWN隔离 | `final-six-groups-18` | 2/3；1个正式停止 | 2/4/2 | 2.009秒 | 3.026秒 | 84/84 |
| 新账号慢速 | 同上 | 3/3 | 5/3/3 | 2.019秒 | 9.009秒 | 96/96 |

合计18次执行，17个已发布结果及1次UNKNOWN安全等待后的明确用户停止。每组出口占用峰值均为2、HTTP并发不超过1，568/568个scope token释放，结束时Route/请求lease断言通过。六组物理出口等待次数均为0，因此不将它们当成容量争用后继续的证明；该契约由既有专项容量等待测试覆盖。

17个已发布结果全部从持久化数据重读：34帖、102条评论、68个评论媒体附件（34 PNG、34 GIF）、17个正文图像、17个带音轨视频及完整ASR、34帧/17拼图。每次执行20次真实TriageEngine调用、每词精选一帖；每GIF按原规则取9帧。50次实际OCR transport与原内容缓存/并发首读规则单列，未虚报全局恰好一次。统计仅计这17个已发布结果，UNKNOWN的部分已做工作单列。

合法换号目标为5次READ、1次认证失败、同owner的两个原授权账号；其他发布任务各4次READ，原预算和已完成结果保留。UNKNOWN在原3次READ、2 settled/1 pending下观察60.0966秒及等待期间2次真实心跳，另外两路已发布后，合成owner调用真实 `control_job(stop_all)`。调度器取得新的执行锁后，数据库为Run `FAILED/cancelled`、Job三态 `stopped`、Admission `RELEASED/CANCELLED/DONE`；Worker返回对象仍为先前的 `INTERRUPTED/pipeline_result_unknown`，两者分别记录。原UNKNOWN attempt、账号pending、READ次数与一小时预算保持不变，没有自动恢复或重放。

主审 `verify_six_group_bindings.py final-six-groups-17 final-six-groups-18` 使用case白名单、JUnit passed门槛及SQLite `mode=ro/query_only=ON`，统一核验17个唯一已发布版本的Run/generation/version/owner/snapshot/hash/Admission/报告会话锚点，并直接核验UNKNOWN的Run/Job/Admission终态及原账本不变。结果 `final-six-groups-combined-bindings.json` 为PASS。两个独立复审lane另行核对原始证据。

35个必需真实浏览器helper及34次必需媒体ffmpeg均退出0；17次可选scene提取退出8，由原cv2回退生成实际可解码帧及拼图。原平台协议的认证拒绝退出1与换号注入相符。原始聚合见 `final-six-group-combined-metrics.json`，不把可选失败伪写成所有子进程退出0。报告走实际adapter/graph和本地渲染路径，本组外部报告provider调用为0，不冒称真实外部模型报告验收。

## 保留的失败、定位与最小修正

- 第15轮退出2：正常第二轮真实browser drain出现PermissionError。清理函数与基线相同；确定性原生反例证明f178和修复前候选都会对仅Z成员组误发信号并报EPERM。真实浏览器有界对照未复现原事件，故原事件唯一成因仍不确定。生产仅原地修正 `_stop_probe_process_group`，有活成员/权限拒绝或观测失败仍拒绝结束；见[清理修复记录](comment-media-v2-browser-drain.md)。
- 第16轮退出2、4组通过：预设UNKNOWN被正式账号保护包装为 `original_operation_pending`，测试观察器漏识别。按精确第三attempt、消费身份、无结果/已drained诊断、已结束Route及原始异常链修正观察器；不宽泛接受同名清理失败。双审还纠正了对取消终态的错误假设，按真实调度器收尾契约核验。
- 第17轮退出1、4组通过：UNKNOWN前态已过，但首次晚导入API混用默认资源库与测试账号库，被M3同库保护正确拒绝，未调用stop_all。仅移动真实API导入到fixture覆写前，隔离collect-only通过；保护未替换。双审确认四个已过业务组不依赖该控制入口，允许明确的4+2验收来源。
- 所有旧收据、私有数据库和未确认操作保留，没有清pending、降预算或替换生产安全规则。精确结束的仅是所属私有pytest/worker，未操作现有服务或真实任务。

## 证据限制与可重现性

- 最终冻结清单 `final-six17-frozen-python.json`、`final-six18-frozen-python.json` 各含App54/Crawler4文件；最后58/58摘要及AST核对通过、两树clean，见 `final-combined-freeze-verification.json`。D后生产仅增加已独立审查的drain局部修复，其余为测试及文档。
- `final-root-regression-receipts.json` 记录各组原命令、退出码、JUnit与收据摘要。各组可能重叠，不把数字直接相加作为架构正确性的证据。第15/16/17轮失败或中断状态原样保留；组合验收逐case选择，不能把混合收据整批标绿。
- 初次全媒体夹具的详情输出目录、ffmpeg白名单、鉴权配置时机和共享私有Store绑定曾不符合正式调用契约，均只修正测试 helper；早期失败/中断仍留存，不作最终通过证据。
- 最终使用真实 TriageEngine、模型响应解析、媒体处理、权限和SQL流程，但平台 search/detail 行及正文媒体来自离线协议子进程；出口维护探测固定文档IP；模型HTTP、讯飞PCM传输及评论媒体HTTP字节由确定性响应替代。因此不是实际平台或模型准确性验收。
- ffmpeg场景候选提取在当前依赖退出8，由原生产cv2回退产生真实帧及拼图；未修改生产抽帧规则。音频提取及必需浏览器/helper仍要求成功。视频静态帧的OCR可命中原文件哈希缓存，实际transport计数单列，不冒称全局恰好一次。
- 本轮在macOS运行真实浏览器及原生进程组反例；未执行Linux真实浏览器验收，不新增Windows兼容承诺。
- 三Worker共享通过正式应用流程建成的私有数据库，不验证空库首次并发迁移。用户仅授权隔离真实浏览器，未触及真实账号、外部平台任务或现有服务。
- UNKNOWN测试设计为保留原一小时预算，观察至少60秒、两次周期心跳、原三attempt及另外两路发布后，再由合成owner正式 `stop_all` 收尾；这只能证明不重放和隔离影响。最终第18轮已实际通过该分支，原未确认操作仍pending，不宣称UNKNOWN可自动恢复。

## 地域测试契约纠正（双独立复审已核验）

`final-geographic-preservation-01` 在已确定属于该隔离组的pytest进程上中断，保留77项通过、两项失败及未完成项，不计整组通过。两项失败均为 `test_geographic_wait_resolution.py` 将收据 kind 改为 `verification` 后，`_retryable_recovery_read` 仍返回可重试。相关 Store 不在本轮V2改动范围。

独立诊断在完整冻结的 `f1780da` 与当前HEAD同样复现两项失败，另发现一项同源旧断言。`verification` 是正式合法收据；当前策略在完成账号隔离、通知和 `verification_recorded` 后允许按原授权池换号。Store 是正式runner之后的可信账本投影，没有发现绕过 `_global_stop` 发起新READ的生产入口。16项正式安全测试和两项地域轮转测试支持这一结论，见 `geographic-safety-triage.md`。

因此仅修正三个测试文件：保留所有未知状态、身份、清理及结算反例，把三处“verification永远禁止”的错误断言换为真实禁止的 `exit_changed`，并新增7个正式路径案例，验证合法隔离后退役/换号，以及缺通知、隔离或proof时无第二READ、无新地域attempt、不得进入退役。没有修改生产策略或新增重试。

`final-geo-contract-projections-01` 36 passed、`final-geo-contract-bridge-02` 7 passed、`final-geo-contract-runner-01` 16 passed，共59个唯一节点。旧失败是被证据说明的过时断言，不能冒称原断言原样通过；前后摘要、红绿收据见 `final-geo-contract-index.json`。

另外纠正运行观察：原202秒主要消耗在已完成测试，`copy.py`的中断位置不能证明挂死。原组共83节点，剩余4个已另行补跑通过；原阶段记录是81通过、2旧失败，保留原貌。两条独立复审均核验本次测试契约修正及正式路径反例，没有发现生产安全判断被削弱；地域旧测试修正与本轮浏览器drain闭环分别保留证据，不以测试数量替代架构或完整链路结论。
