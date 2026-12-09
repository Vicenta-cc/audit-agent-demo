# V2 最终隔离验收记录

状态：**BLOCK，未批准交付。** A → B → C → D 已顺序提交并分别双独立审查通过；最终三用户验收遇到真实浏览器清理阻断。最终独立代码审查为 `REQUEST CHANGES`，架构审查为 `BLOCK`，详见 [独立复审](comment-media-v2-final-review.md)。

生产冻结：App `d49a73bca7b1c6b062c8868a42902ebe67e7a193`，Crawler `a36f5f56084ed8a2eb71857f6bc8c8384932f22b`。验收根：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。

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

## 三用户门槛：首轮通过，第二轮阻断

正常30秒周期心跳的三轮完整成功、合法换号、一用户UNKNOWN另外两用户继续，以及新账号实际限速分别记录。每次自动执行唯一已发布版本须与原Run/generation/version/owner/snapshot及Admission、报告会话一致。正文图片、有音轨视频ASR/OCR、评论文字/PNG/GIF须逐项从持久化结果重读核对，失败附件组不得代替成功媒体组。

最终命令为隔离 runner 执行 `tests/test_transaction_business_continuity.py -k 'not smoke' -x`，收据目录 `final-six-groups-15`。该命令计划六组：正常三轮、合法换号、UNKNOWN 隔离、新账号慢速；实际退出2，仅第一轮是完整通过节点。

| 正式组 | 实际结果 |
|---|---|
| 正常第一轮 | 3/3 PUBLISHED，三路实际周期心跳2/3/2次；每路20次真实初筛调用、每词精选一帖；正文图像、带音轨视频、ASR/OCR、6条评论及4个评论附件的持久化绑定断言完成。 |
| 正常第二轮 | 2/3 PUBLISHED；第三路首次 detail 后 browser drain 失败，保留原工作等待，无第三次 READ；整组人工精确中断，不计通过。 |
| 正常第三轮、合法换号、UNKNOWN、新账号慢速 | 未在最终冻结运行中执行，不计通过。早期 smoke/调试收据不得替代。 |

首轮实际出口占用峰值2、HTTP并发检查通过；全局最小请求间隔约2.011秒，各账号最小间隔均超过3秒；96个 scope token 全部释放。首轮记录的物理出口等待次数为0，因此它不能单独证明容量争用后继续；该契约仍需专门容量等待测试。新账号策略应为账号基础3秒乘慢速因子3，即9秒，最终慢速组尚未验证。

主审另外用 `verify_final_report_bindings.py` 以 SQLite `mode=ro`、`query_only=ON` 重读两轮数据库：已有5个发布结果各有且只有一个已发布版本，generation、Run、Admission、owner/task、会话锚点、snapshot ID/hash全部一致；失败一路明确排除。收据 `final-session-binding-verification.json`。这证明已发布子集绑定正确，不能补足三轮连续成功。

第二轮失败在 `crawler_route.py:2534` 的 `os.killpg(SIGTERM)`，完整异常链为 browser close → receipt drain → PermissionError → AccountOperationPending → original_operation_pending。已保存 `final-browser-drain-blocker.json` 和 `final-acceptance-blocker.md`；没有吞异常、跳过 drain、降预算、换号或重放。测试的 pytest/runner及失败 worker/helper PID在退出后只读核对均已不存在；私有数据库仍保留未结算现场，没有清 pending。

基线比较和后续范围见 [最终独立复审](comment-media-v2-final-review.md)。A—D通过不覆盖此阻断，停止追加生产补丁与交付推进。

## 证据限制与可重现性

- 最终冻结清单 `final-frozen-python-sha256.json` 包含App53/Crawler4个修改过的Python文件；结束时57/57摘要仍匹配，见 `final-freeze-reverification.json`。D提交后没有生产文件修改。
- `final-root-regression-receipts.json` 记录各组原命令、退出码、JUnit与收据摘要。各组可能重叠，不把数字直接相加作为架构正确性的证据。最终失败收据退出2，不能因包含一个passed节点而标绿。
- 初次全媒体夹具的详情输出目录、ffmpeg白名单、鉴权配置时机和共享私有Store绑定曾不符合正式调用契约，均只修正测试 helper；早期失败/中断仍留存，不作最终通过证据。
- 最终使用真实 TriageEngine、模型响应解析、媒体处理、权限和SQL流程，但平台 search/detail 行及正文媒体来自离线协议子进程；出口维护探测固定文档IP；模型HTTP、讯飞PCM传输及评论媒体HTTP字节由确定性响应替代。因此不是实际平台或模型准确性验收。
- ffmpeg场景候选提取在当前依赖退出8，由原生产cv2回退产生真实帧及拼图；未修改生产抽帧规则。音频提取及必需浏览器/helper仍要求成功。视频静态帧的OCR可命中原文件哈希缓存，实际transport计数单列，不冒称全局恰好一次。
- 三Worker共享通过正式应用流程建成的私有数据库，不验证空库首次并发迁移。用户仅授权隔离真实浏览器，未触及真实账号、外部平台任务或现有服务。
- UNKNOWN测试设计为保留原一小时预算，观察至少60秒、两次周期心跳、原三attempt及另外两路发布后，再由合成owner正式 `stop_all` 收尾；这只能证明不重放和隔离影响。最终UNKNOWN组尚未执行，不能声称其收尾分支已获最终验收。

## 地域测试契约纠正（双独立复审已核验）

`final-geographic-preservation-01` 在已确定属于该隔离组的pytest进程上中断，保留77项通过、两项失败及未完成项，不计整组通过。两项失败均为 `test_geographic_wait_resolution.py` 将收据 kind 改为 `verification` 后，`_retryable_recovery_read` 仍返回可重试。相关 Store 不在本轮V2改动范围。

独立诊断在完整冻结的 `f1780da` 与当前HEAD同样复现两项失败，另发现一项同源旧断言。`verification` 是正式合法收据；当前策略在完成账号隔离、通知和 `verification_recorded` 后允许按原授权池换号。Store 是正式runner之后的可信账本投影，没有发现绕过 `_global_stop` 发起新READ的生产入口。16项正式安全测试和两项地域轮转测试支持这一结论，见 `geographic-safety-triage.md`。

因此仅修正三个测试文件：保留所有未知状态、身份、清理及结算反例，把三处“verification永远禁止”的错误断言换为真实禁止的 `exit_changed`，并新增7个正式路径案例，验证合法隔离后退役/换号，以及缺通知、隔离或proof时无第二READ、无新地域attempt、不得进入退役。没有修改生产策略或新增重试。

`final-geo-contract-projections-01` 36 passed、`final-geo-contract-bridge-02` 7 passed、`final-geo-contract-runner-01` 16 passed，共59个唯一节点。旧失败是被证据说明的过时断言，不能冒称原断言原样通过；前后摘要、红绿收据见 `final-geo-contract-index.json`。

另外纠正运行观察：原202秒主要消耗在已完成测试，`copy.py`的中断位置不能证明挂死。原组共83节点，剩余4个已另行补跑通过；原阶段记录是81通过、2旧失败，保留原貌。两条独立复审均核验本次测试契约修正及正式路径反例，没有发现生产安全判断被削弱；这不改变浏览器drain导致的最终BLOCK。
