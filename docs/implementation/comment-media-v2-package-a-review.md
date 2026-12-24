# V2 包 A 独立审查记录

日期：2026-12-09。范围为 `97b6187` 之后的包 A 生产代码与回归测试；不代表 B/C/D 或最终业务验收。

## 两条独立审查

- `review_a`（code-reviewer，独立上下文）：APPROVE，CRITICAL/HIGH/MEDIUM/LOW 均为 0。复核了全部 A 生产差异、测试和规格；地域夹具补充修改再次 APPROVE。
- `architecture_a`（architect，独立上下文）：CLEAR。地域夹具补充修改再次 CLEAR。
- 综合结论：APPROVE。完整测试门槛另以执行记录和收据为准，审查结论不替代测试完成。

已核对的核心边界：reserve → 固定身份 → 当前 prepare 授权 → 重检 → issue → READ；票据时间从 issue 开始；未 issue 的业务 borrow、媒体与子进程入口受阻；旧 acquire 复用同一路径；未知签发仍先注册清理；WAIT 保留累计预算与执行权检查。未恢复 renew RLock，未削弱 owner CAS、IP/generation、账号互斥和 UNKNOWN。

最强反对意见：prepare 仍会占用账号和出口资源，issue 后仍可能发生等待。本包不解决所有争用；这些边界已经写入 V2，不能以增加自动 UNKNOWN 重放或新续命时钟规避。

## 回归证据与修正

收据根：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。

- `a-direct-complete`：101 通过。
- `a-boundary-final`：28 通过（与其他组有重叠）。
- `a-runner-final`：129 通过。
- `a-geographic-lifetime-final`：4 通过。
- `a-remaining-final`：37 通过。
- `a-network-detail`：2 通过（包含在后续入口组）。

每组以上计数对应 exit 0 收据；不将重叠组相加为独立用例数。AST 检查及 `git diff --check` 通过。

保留的失败/中断证据：首次隔离测试发生仓库 tests 命名空间冲突，修复测试启动器；旧续期测试调用已删除函数，改为现有 owner API；新晚签发时钟夹具越过出口缓存有效期，改为合法窗口并增加过期拒绝负例；地域夹具补齐合法配置、跟踪 reserve、透传 close 返回值，安全断言全部保留。`a-business` exit 2 是中断，已完成 62 项不能算整批通过。最终入口组以 `a-business-core-final` 收据为准。

本包没有 Crawler、前端、部署、运行中服务、真实账号或历史任务修改。

最终主控核验：`a-business-core-final` 53 项 exit 0。六个最终成功组去重 332 项，全部无失败、错误或跳过；原综合组 105 项覆盖完整。完整索引为验收根 `a-verification-index.json`。
