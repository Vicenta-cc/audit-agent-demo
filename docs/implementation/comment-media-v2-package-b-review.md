# V2 包 B 独立审查记录

基于 App `0562928`、Crawler `a8cc731`，2026-12-09。最终冻结代码已通过双独立审查。

## 第一轮：REQUEST CHANGES

- `review_b`：APPROVE，0 条确认缺陷；18 个 Python 摘要与冻结清单一致。
- `architecture_b`：BLOCK。一项 HIGH：新启动恢复的“当前账号重试”在账号池调用处仅传 preferred_id，清理后原账号被占时可能直接选备用账号，不经过 SWITCH_ACCOUNT 决策。
- 综合结论：REQUEST CHANGES。测试通过不覆盖这个竞争窗口，不以代码 lane 的 APPROVE 覆盖架构阻断。

证明边界已获确认：父端精确 nonce/identity/request/child/claim 与 drain；重启裸 terminal 不补父端接受；初次初始化与 renewal 区分；只有 COMMIT 前原生 BUSY、成功 rollback/close 且未 Popen 才能证明未启动；未知提交/进程/清理不重放。

修复范围：先用独立进程占住原账号的竞争反例复现，再仅对受证 startup_rejected→RETRY_CURRENT 及本次 launch 未提交自动继续复用 pool.claim(required_id=原账号)。正常新 work、既有调度和其他合法换号保持原行为，不新增状态或重试框架。必须补新 work 不继承约束的反例。修复后重做两 lane 的增量审查。

## 第一轮测试证据

验收根：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。

- App 成功组：b-regression-02 283、b-offline-route-03 96、b-child-final-02 13；去重 309。
- Crawler：b-crawler-01 58 成功、1 模块跳过；补定位后 b-crawler-paired-02 34 成功，去重 92。跳过本身不计通过。
- 13 个真实离线子协议场景分为 6 个继续成功、7 个未知/控制安全停止，不混计连续性。
- b-regression-01 误选的 13 个 Camoufox 用例在 NSS certutil 前置断言失败，未启动浏览器，不计通过；未为此安装或变更共享依赖。后续选择限于无浏览器的离线节点。
- 历史失败收据保留，完整成功节点索引 b-verification-index.json。上述是第一轮冻结代码结果，不能自动覆盖后续修改。

## 第二轮：REQUEST CHANGES

第一次竞争修复后 App 153 项及离线子协议 3 项通过，冻结 19 个 Python 文件。但双 lane 又独立确认一项 HIGH：launch 未提交后的局部绑定在重新取得账号时清除过早，Route 容量拒绝后仍可能隐式换号。代码审查 REQUEST CHANGES，架构 BLOCK。

新增连续故障反例 b-capacity-binding-red-01 三例均失败，证明中间容量等待会丢失约束。修复限制在 runner 的绑定释放时机和竞争测试，不改账号池或增加持久化状态；待新的冻结代码和双轨结论。

## 最终结论：APPROVE / CLEAR

- 代码 lane `review_b`：APPROVE，0 未解决问题。
- 架构 lane `architecture_b`：CLEAR，两轮账号绑定阻断均关闭。
- 局部绑定跨全部预 READ 容量等待保留，在已知 READ 收据及账号/Route 安全结束后才释放；UNKNOWN/清理未知仍安全停止，后续 AUTH_INVALID 可合法换号，新 work 不继承约束。
- 最新增量 b-capacity-binding-green-02 为 156 passed、exit 0，含 10 个竞争场景。B 累计成功节点去重 App336 / Crawler92；各组对应具体冻结阶段，最新 runner 增量由 156 项重新覆盖，不把旧收据冒充全量重新执行。
- 根代理独立核对全部 19 个冻结摘要、JUnit、收据和 diff 检查。冻结清单及阶段对应见验收根 b-frozen-python-sha256.json / b-verification-index.json。
- 配套 Crawler 提交：`a36f5f56084ed8a2eb71857f6bc8c8384932f22b`。

通过范围仅为 B 的隔离协议与边界验证；不代表 C/D、真实平台或完整三用户验收通过。
