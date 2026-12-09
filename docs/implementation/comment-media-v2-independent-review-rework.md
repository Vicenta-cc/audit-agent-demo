# V2 独立复审后的最小修正

日期：2026-12-09。本文件记录修正范围与验收门槛；阶段结果不能替代最终批准。最终结论及本机切换状态以本机验收根中的补充复审、六组和 runtime 收据为准。

独立审查对象为 App `b45c2541c5b85c8be0303bc6e4958e7cf209b751`、Crawler `a36f5f56084ed8a2eb71857f6bc8c8384932f22b`。审查结论是 REQUEST CHANGES / BLOCK；原验收通过不能消除本轮反例。完整报告保存在 `/Users/ext.wanghongtao6/Documents/Codex/acceptance/v2-independent-astra6-high-20261209/REVIEW.md`。

用户已选择：先完成独立审查及必要修复，再更新本机 23339。当前服务保持旧版；不操作真实账号、历史任务、pending、共享依赖或远端部署。

## 本轮修正包

1. **H1，审核持久化边界**：在实际评论收据、审核证据 JSON 和评论媒体输出写入处标识存储失败，贯通四条审核入口、流式线程和已有 Worker 中断路径。保留异常原因、取消／失权对象；不把 provider 的普通 OSError 当成本地存储错误，不增加整帖或 provider 重试。已返回而未落盘的数据不能承诺跨进程恢复。独立复审补充发现实际发布 guard 的 `RunFenceBusy` 也会被误归类；仅在相同显式写入边界识别该异常，保留 cause，不改 SQL 事务算法。
2. **H2，进程停止与输出交接**：Route 与 Spool 复用一个绑定实际 Popen 的只读原进程组观测，保留 leader 已退出、无非 Z 活成员、观测成功、Profile 和 owner/FD 检查。Spool 不信任可变 drained 布尔，不以 EPERM 单独证明成功。覆盖成功与失败清理、真实交接／receipt／账本组合；不声称 PGID 扫描等于所有 detached 后代已结束，不扩展成通用进程管理器。
3. **M1/M2，已有媒体入口**：原地替换当前 ffmpeg 不支持的 `-vsync` 参数，保留 OpenCV 回退、抽样及预算规则，增加有限诊断和带转场素材验证；后端按现有 Crawler/前端分隔契约保留 URL 内合法逗号。无新增依赖，不改变旧已冻结媒体收据。
4. **验收和文档**：新增以 required 模式初始化的私有 HTTP 登录、Cookie、CSRF、owner 操作及跨用户拒绝验证；再冻结最终源码运行六组完整审核，独立核验唯一报告与资源／账本。旧失败收据不覆盖。

各包先取得故障反例，再做定向回归；完成后由独立代码和架构审查逐包给出结论。最后再更新本机实例，不以局部测试替代组合验收。

## 保持与延期

保留 A/B/C、D 已有效部分、owner 续期及 CAS、移除 renew RLock、账号／Profile 互斥、IP/generation、授权池、限速、预算、UNKNOWN 不重放、取消／暂停／恢复、所有已列业务功能及每词精选一帖。报告只保留基线失败恢复、新调查轮次、版本和归档，不新增已发布同任务新版本入口。

本轮不扩展到 Hermes 通用清理、ReportQueryFacade 自定义数据库装配、独立 Crawler WebUI 鉴权、全仓 I/O 类型体系、跨库恢复重构或 Linux/Windows 支持重建。独立 WebUI 不属于正式启动服务。地域 Store 的防御性 proof 检查与 launch BUSY 跨调用重入先保留审查记录，未证明正式绕过前不新增恢复状态。若本轮实测证明其中某项是必要安全前提，则报告阻断并重新评估范围，不强行更新。

## 更新本机 23339 的门槛

- 必须修复的反例消除；安全反例仍拒绝；代码审查 APPROVE、架构 CLEAR，均有独立证据。
- 新六组：正常三轮、合法换号、一路 UNKNOWN 另两路继续、新账号限速；18 个私有 Run，预期 17 个唯一发布，UNKNOWN 只计正式停止与不重放，不计自动恢复成功。
- 审核覆盖正文图、视频帧／拼图／ASR／OCR、评论文字／PNG／GIF；按实际 source 说明平台和模型替身。校验原账号池、预算、限速、心跳、资源释放、Run/generation/版本/快照/会话绑定。
- required HTTP 鉴权独立真实装配通过；前端测试、类型检查、构建及实际资产一致。
- App/Crawler 固定完整 SHA 且干净；只读预检先于停服务；重新确认无活跃任务／扫码操作、控制器进程归属正确，保留可回滚配置和前端产物。
- 保留该实例现有业务配置与数据；不清历史 pending、不初始化已有数据库、不用端口杀进程。仅通过既有 runtime 控制器受控切换与重启。

上述隔离验证不等于真实平台、真实模型准确率或真实 ASR 三用户业务验收；更新后由用户手工测试，代理不擅自执行真实采集任务。

## 修正证据（阶段结果）

所有收据位于 `/Users/ext.wanghongtao6/Documents/Codex/acceptance/v2-review-fixes-20261209`。测试仅使用私有数据和隔离外部响应。

| 修正包 | 故障证据 | 当前回归 |
| --- | --- | --- |
| H1 | 内部写入 EIO、清理遮蔽失权、独占证据覆盖均有红测；`h1-fence-red-01` 十条反例中真实 Worker 错误完成审核 | `h1-fence-regression-01` 364 通过；争用后进入 `INTERRUPTED / pipeline_result_unknown`，无帖子失败计数和报告；LeaseLost/Interrupted 原对象透传 |
| H2 | stopped/Spool 判定冲突、旧 latch 后出现活组、观测失败均保留红测 | `h2-final-03` 228 测试及 6 subtests 通过；3 个异步原测试由 evidence-only asyncio.run 适配执行通过；`h2-startup-01` 原测试 14 通过 |
| M1/M2 | `media-red-01` 4 失败、2 通过；当前 ffmpeg 参数失败及逗号 URL 反例 | `media-green-01` 50 通过；真实转场视频、真实 OpenCV 回退、实际 Crawler 序列化及收据复用 |
| HTTP | 旧验收导入时关闭鉴权；新装配固定私有数据库、required 后首次导入 main | `http-three-final-01` 2 通过，单用户全链路 `http-smoke-02` 1 通过；三用户组合仍待六组 |
| 前端 | 前端源码未改，独立产物构建 | 类型检查通过；提供显式 API proxy target 后构建通过；51 项逻辑/SSR 测试通过 |

HTTP 使用新进程内 ASGI TestClient，真实中间件、Cookie、CSRF、principal 和路由；不执行启动恢复 lifespan，避免修改在途 UNKNOWN。它不是浏览器 UI 或真实 TCP 三用户验收。完整模型／平台响应在隔离验收中仍为替身，真实浏览器、媒体解码和抽帧、Worker 与心跳均保留。

原始 `os.killpg` 权限错误缺少当时系统现场，仍不能确定唯一原因。本轮证明并修复停止观测与 Spool 交接不一致，以及具体可重现的僵尸进程机制；不将其冒称为原事件的完整系统根因。

历史 provider 包装可能把控制异常转为 provider 错误，后续健康 fence 仍拒绝提交；本轮未证明越权发布，作为 MEDIUM 追踪项保留，不扩展修改模型调用层。旧失败收据和旧验收报告保留；本文件的新门槛优先于旧报告的阶段批准。

## d9d550d 的复核结果与最后两个补充包

同一冻结 `d9d550d` 的 `final-six-groups-01` 六组全部通过（668.04 秒），只读核验得到 18 Run、17 唯一发布及 1 个 UNKNOWN 正式 owner 停止；506 个 HTTP 检查、46 次周期心跳、568 个令牌释放、35 个 browser helper、17 次场景 ffmpeg 退出成功。真实平台、模型和 ASR 响应仍为隔离替身。

随后 Astra 6 High 独立故障注入确认三处具体遗漏，因此该版本的最终结论是 **REQUEST CHANGES / BLOCK**，覆盖早先两个阶段批准。证据为验收根 `final-astra-review.md`、`astra-final-storage-red-01`、`astra-final-stop-red-01`，保持原样。

两个补充包：

- H1a/H1b：同一显式发布 guard 识别本地 SQLite 错误；视频 timeline 的输出目录、选定帧复制、索引写入复用已有持久化标记。异常持久化文案只附固定原因类别和整数 errno/sqlite_errorcode。SQL 事务算法、重试、Worker、pipeline 未改。`supp-h1-regression-01` 389 通过，含原独立反例；三个视频故障的真实 Worker 均中断、ASR 一次且已有收据保留、零失败帖子和报告。
- H2b：正式 dy Spool＋POSIX 的 stop_process 复用现有共享停止函数，避免冗余 SIGKILL 推翻合法 verification 收据。真实停止失败仍 sticky，Profile/FD/owner/UNKNOWN 不变；其他 transport 和非 POSIX 原路径保留。dy 采用共享 stopper 的 2 秒 TERM 宽限及已有 wait/drain 上限，替代旧独立 10＋5 秒路径；真实顽固子进程时序已验证。`supp-h2-green-01` 130 通过，真实 leader 退出／后代存活用例另 1 通过。非 POSIX 仅模拟测试，不声称 Windows 实机验收。

两包先记录红例，再完成局部回归；作者没有自行批准。下一步只进行一次合并独立复审、一次新固定版本完整六组及只读证据核验，保留 d9d550d 的全部旧证据，不覆盖为新结果。

## 固定退出条件

用户明确质疑无限 review—修复循环。本轮终点限定为上述三处已证缺口和本次改动的直接回归；审查检查完整调用链，不重新发起无边界全仓找问题。历史非阻断项目延期，不搭车。

新版本达到代码 APPROVE、架构 CLEAR、六组及本机预检门槛后，就更新 23339 交给用户实测。若这次最终门槛仍有执行权、账号互斥、UNKNOWN 或结果正确性的实证阻断，停止该候选交付并报告，不自动再接新一轮补丁。全仓零 Bug 不是交付条件；测试轮数也不能成为放行已知安全缺陷的理由。
