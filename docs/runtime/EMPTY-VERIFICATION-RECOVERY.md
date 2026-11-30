# 空结果与验证账号恢复（2026-11-26）

状态：隔离工作树中的未提交改动；整体 REQUEST CHANGES。未部署、未使用真实账号采集。
本文件覆盖旧阶段说明中“空结果正常结束”及“验证一律中断整单”的策略；不改变 claim-local 等待协议。

## 范围与调用链

仅已有统一恢复入口启用本策略。普通与地域均复用 CollectionRecoveryRunner、decide_recovery、按需账号池及原冻结启动预算；无新轮换循环、Scheduler 或 Worker admission 状态。

- 实际空搜索页和空详情生成 typed `empty_output` / `COLLECTION_EMPTY_OUTPUT`，不要求先证明故障原因。整个 CrawlOutput.contents 为空也进入同一恢复决定。非空末页的 has_more=false 仍正常完成；业务筛选未入选不是爬虫空结果。
- 先按冻结 R 有限同号优先重试；当前账号暂忙、失去授权或不可用时，沿用账号池跳过它、选择其他合格账号的既有规则，不为同号重试额外阻塞资源。之后扫描其他合格账号；后续空结果继续受原累计启动额度限制。旧成功记录没有新 empty_policy 标记时不追溯改写。
- 普通搜索空页前的部分内容通过已 drain 的 typed 错误携带、原 READ 身份及 hash 归档。只有已结算已确认的空页 READ 才能参与最终结果去重合并；优先保留旧内容来源，不超过冻结候选数。验证发生前的部分页另须具备完整 READ 身份绑定的 search-complete 标记：整页媒体、作者、评论及内容导出全部完成后才写标记，适配器只携带匹配集合；来源缺失、证据损坏或读取失败保留 pending，不继续新采集。详情半成品不能借此交付。预算耗尽时保留私有证据，不把未完成关键词冒充完成。
- 地域复用 v3 logical batch 的 items、request/author charges；空页不写 complete_batch。新会话显式记录 empty_result_restart，保留原账号来源，可能重复或漏采。不宣称跨账号游标一定可用。

## 验证账号

当前 producer 分类为 verification 的信号（包括现有分类中的 401/403）按用户选择的恢复策略隔离当前账号后换号。原始 scope/code 保留；本地 scope=account 不构成平台限制仅针对账号的事实证明。该策略不赋予额外平台权限或取消已明确的限流、共享出口、授权及执行权限制。

账号隔离采用现有 ACCOUNT_CHALLENGE；等待时间过去不会自行解除。旧 browser/Route/borrower 安全结束、结果已确认、通知完成后，使用现有 progress receipt 保存身份/代际精确匹配的隔离证据。已结算验证记录不再永久阻断任务；未知通知或隔离写入仍保留原 pending，不能盲目重放。

账号后来经合法流程解除隔离，不会使过去已确认隔离的历史操作重新阻断原任务。首次使用另一账号仍重新核验授权、互斥、固定出口、当前 claim 与请求权限。每个新 attempt 使用真实新账号身份，旧 receipt 不变。

## 边界、兼容与验收

不删除故障账本、token、receipt、unknown-result 核对、请求分类额度或启动上限。换号/Runner 重建不刷新预算；本地等待仍同 claim 共享，跨 Worker 精确累计等待秒数不保证。

App 与 Crawler 需要配套升级才能覆盖“非空部分成果后出现空页”；旧 Crawler 会隐藏该事件。含新 empty_output receipt、empty_result_restart 连续性和验证隔离证据的活跃任务不支持旧 writer 混跑。旧报告仍保持其冻结快照；回滚不得删账本、清 pending 或重置额度，应先安全收敛并隔离新协议任务。

必须以离线真实调用链验证普通/地域、首次/后续空页、A→B→C、部分成果保留、完整业务交付、恢复重入不重复、验证隔离/解除、未知提交及关闭保护。单元替身成功不代表真实平台验收。独立 Code Review 与架构审查完成后仍保持 REQUEST CHANGES，真实三用户并发和完整报告验收另行授权。
