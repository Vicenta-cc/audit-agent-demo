# V2 浏览器清理最小修复记录

2026-12-09 用户追加授权：对比基线与当前版本、复现定位、证据驱动局部修复，独立 review 后完成六组验收。仍禁止部署、真实账号和历史任务操作。此前最终 BLOCK 保留作历史证据，以本轮新证据判断是否解除。

## 修改前计划与边界

1. 比较 `f1780da` 与 `e90a7e7` 清理调用链，使用同固定浏览器资源、全新私有Profile和合成用户做有界对照。区别清理函数对照与整套基线端到端；不把单用户通过当成原三用户问题已解决。
2. 记录真实 PID/PGID、UID、启动身份、退出码、组成员状态和信号 errno。补确定性退出状态反例，先红后绿；真实权限拒绝和观测失败仍要拒绝结束。
3. 生产改动限定原 `backend/audit_agent/crawler_route.py` 中的进程组清理边界。复用现有 `alive()` 扫描、`process.poll()/wait()`、`stopped_recovery_only` 与后续Profile锁验证。暂不改其他模块，不加通用重试、持久化状态或新恢复入口。
4. 必须保留：活后代清理、账号/Profile/跨进程互斥、Run/Route/claim身份、取消与失权、原等待预算、UNKNOWN不重放，以及仅原owner轮询清理且轮询不得发送信号。
5. 定向测试与现有清理/续期/输出交接回归后，两个独立lane审查该窄补丁。通过才冻结源码并重跑六组：正常三轮、合法换号、UNKNOWN隔离和新账号慢速；完整媒体及唯一报告照原门槛核验。

若只观察到PermissionError而无法取得充分结束证明，保留原失败；不得把异常本身当成进程已消失，也不得仅依据leader退出标记整组drained。

## 初始证据

- 三个清理函数及receipt `_drain` 与基线原文一致；`start_asset_browser_child` 本轮有 `require_issued()` 差异。隔离诊断加载固定原文函数，实际启动路径仍为当前版本，因此不是整套基线E2E对照。
- `final-drain-baseline-01`、`final-drain-current-01` 各1用户/2真实browser session均通过；原killpg观察为ESRCH，未复现原EPERM。这不消除原三用户失败。
- `drain-native-exited-group-01`：新建且已reap的简单子进程组12/12返回ESRCH。
- `drain-native-zombie-group-01`：同UID的仅Z成员进程组3/3原生返回PermissionError/errno1。此为系统语义复现，尚不能单独证明原浏览器事件成因。
- Apple公开XNU [`kern_sig.c`](https://github.com/apple-oss-distributions/xnu/blob/ac9718fb1af618d5ce8678d0dc6e8a58f252216f/bsd/kern/kern_sig.c#L1676-L1722) 先查进程组、过滤SZOMB，再在可发信号成员数为0时走POSIX的EPERM分支；尚未将该源码版本与本机内核构建逐一匹配，以上本机原生实验是直接证据。

证据根：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。原失败收据不覆盖、不删除。

## 定位与局部修改

确定性原生反例创建私有进程组，回收leader，并由控制pipe管理的另组parent暂时保留一个同原PGID的Z后代。基线函数在 `drain-baseline-native-red-01`、当前函数在 `drain-regression-red-01` 均抛出系统原生PermissionError/errno1；不是用mock伪造该系统错误。测试结束通过pipe令parent回收Z并退出，没有宽泛kill或操作其他进程。

有界真实浏览器对照完成四组：基线/当前清理各一组单用户、各一组三用户，共16个browser session。均通过，未捕获EPERM或Z。完整记录在 `drain-diagnostic/final-bounded-summary.{json,md}`。因此本次可以确认并修复“僵尸组被多余信号误判为清理失败”的缺陷，但不能宣称已经唯一解释先前偶发浏览器事件。

生产只原地调整 `_stop_probe_process_group`，15行增加/11行删除：

- 已有 `poll()` 确认leader退出且原 `alive()` 确认组内无活成员时，不再发送多余终止信号。
- TERM/KILL遇PermissionError时重新检查同样两个条件；有活leader/后代或检查失败，继续失败，不能标记drained。
- 保留正常TERM/KILL时限、wait与最终组检查。`stopped_recovery_only` 仍不发送信号，后续Profile锁验证、receipt关闭、Route结束记账及bundle失败保留均未改。

这是原PGID的结束证明，不扩张为全session/任意逃逸进程树证明。原实现的PID/PGID假设未改，Profile/FD防线仍须执行；本轮不新增另一套进程身份状态管理。

## 局部补丁验证与审查

- `drain-regression-red-01`：修改前8失败/5通过，包含确定性原生EPERM；原失败收据保留。
- `drain-regression-green-01`：修改后13通过。覆盖无成员/Z、活后代、真实权限拒绝、TERM/KILL退出竞态、观测失败、owner-only无信号及真实子进程。
- `drain-boundary-regression-01`：87通过、1排除。包括账号claim、Profile与资源锁、清理重试、真实活后代、输出交接等既有契约。
- 唯一排除项要求临时目录以macOS `/var/` 开头，与隔离runner固定TMPDIR冲突；先前原组41通过/1夹具失败留存。`drain-var-alias-01` 在独立 `/var/tmp/audit-v2-drain-alias-*` 目录执行原测试函数和原断言，1通过并回收私有目录。没有修改生产或原断言。
- 独立代码lane：36通过、AST和diff检查通过，APPROVE仅限本补丁。固定摘要 `drain-fix-source-01.json`。
- 独立架构lane：CLEAR仅限本补丁。独立AST比较确认其余生产定义未变，核对原Profile/FD护栏、owner-only清理及新鲜测试收据。最强反方为PGID观察不能证明任意逃逸进程树；本次保持既有边界，不扩大为全树生命周期改造。
- `drain-protocol-renewal-regression-01`：36通过，覆盖完整共享启动helper、账号/请求续期、失败清理隔离及评论媒体Route传输。
- 局部审查合并结论为APPROVE / CLEAR。随后完成第17轮四组＋第18轮两组的六组隔离验收：17发布、1次UNKNOWN正式停止，统一只读跨库核验PASS。局部测试与完整验收分别留存，见[最终验收记录](comment-media-v2-final-acceptance.md)。

## 完整验收中的测试修正

最终测试额外修正UNKNOWN观察原因、正式取消后的调度收尾断言，以及真实API首次导入的同库装配时序。三者都只改变测试，生产仍固定为本补丁；每项均经代码及架构独立复审。旧第16/17轮收据保持中断/失败，只有逐组完整通过的第17轮正常三组及换号、以及第18轮UNKNOWN和慢速纳入最终集合。两个来源之间仅移动一处API导入，全部其他AST及生产摘要一致。

本次完成的是macOS私有浏览器与夹具外部服务的隔离验收。Linux实际浏览器、真实平台账号、真实模型与ASR业务运行均未纳入本轮授权；没有部署或现有服务重启。
