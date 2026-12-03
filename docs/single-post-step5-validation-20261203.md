# 单帖调查第 5 步：统一准入、Worker 与恢复合同

日期：2026-12-03。应用基线 `41163e42ae055e0d1fd02245d47fa4d24595fdae`，MediaCrawler 基线 `ba5c9dd`。沿用工作树 `codex/douyin-single-post-entry-20261202`，保留第 1–4 步改动。本步不修改爬虫代码、数据库 schema 或前端。

## 阶段范围

单帖接通原确认准入、Worker、恢复工厂、持久预算、继续执行、公共控制 API 和完成摘要。使用原号池、账号操作锁、路由、换号和重试机制，没有新增 Worker、调度器或重试循环。

**公开创建仍保留 `DETAIL_EXECUTION_UNAVAILABLE`。** 此步完成运行恢复接线，不代表第 6 步任务证据隔离、完整审核报告与前端已经完成，更不代表线上验收通过。不能只删除这个门禁就发布。

本轮测试使用隔离数据库、真实确认/冻结及执行组件、离线 typed READ 生产者和路由替身。未真实请求抖音、未实际验证 VPN/出口 IP，未启动生产 Worker、提交或部署。出口 IP 与账号续租实现没有改写；由单帖进入既有 runner/route 调用链。

## 修改位置与复用

| 位置 | 本步修改 |
| --- | --- |
| `backend/task_admission/execution.py` | 增加纯函数 `collection_recovery_protocol`，集中资格判断；它不代替用户、claim、账号或租约授权。 |
| `backend/task_admission/store.py` | 受保护启动、接管和续跑复用资格判断，实际账号仍由旧操作绑定检查。 |
| `backend/investigation_creation/store.py` | 合法单帖签发协议 1；复用原恢复命令队列、所有者/状态/claim 校验；保留原 raw marker 的恢复 prepare 防线。 |
| `backend/investigation_creation/worker.py` | 单帖进入原等待和恢复循环；完成分类必须读取单帖权威摘要，不因标记损坏跳过。已启动/已发布报告仍保留原收据协调规则。 |
| `backend/audit_agent/ordinary_collection_recovery.py` | 原工厂扩展 detail 业务合同，冻结一个工作单元；复用 `BudgetPlan`、progress 文件、ledger、账号池和 runner。 |
| `backend/audit_agent/pipeline.py` | 首次执行及继续分析识别 detail 协议；要求验证过的冻结 Run；无合法恢复资格时不能降级旧采集或旧分析路径。 |
| `backend/investigation_creation/adapters.py` | 恢复配置验证和摘要重建接入 detail；复用同一个合同投影核对 admission、冻结 Run、账本、目标工作和尝试阶段。摘要只读，不创建 runner 或补预算。 |
| `backend/main.py` | 原控制 API 的继续采集、继续分析、补充分析、结束采集接入统一资格判断；复用原入队、幂等及所有者检查。普通未鉴权 search 保留原分派。 |

业务分支只有明确的 `crawl_mode=detail` 差异：不需要关键词、候选打分和 triage_mode；目标是冻结的规范作品链接，三项数量严格为整数 1。detail 使用普通协议 1；地域协议 2 保留原定义。没有引入新开关或并行实现。

普通搜索的 `_requested_contract` 字段及序列化、预算工作数公式、历史合同恢复、详情 work_id 和 descriptor 均保留，另有 golden 对照。两处旧测试替身补齐真实接口：普通 admission 加 `crawl_mode=search`；旧控制接口的 CreationStore/Run 替身补 `admission.enabled` 和冻结模式。未为测试增加生产容错路径。

## 恢复合同与身份

detail 冻结平台、模式、规范链接、作品 ID、总数、评论数量/开关、媒体开关、楼中楼、并发和速率，以及原预算和启动重试上限。工作标识继续使用第 4 步的 `single-post:detail:<content_key>`。

首次执行冻结当时的合法账号集合；恢复读取原合同和 ledger，不重新扫描账号来扩大预算，不因 triage 设置、启动重试配置或 claim 改变而重算。账本与合同不一致、合同丢失、目标或采集参数变化均拒绝恢复。测试实际耗尽 9 次 launch 后重建工厂，剩余额度仍为零。

同一任务的成功收据可重放，重建 Pipeline、Store 或 claim 不重复 READ。停止时不交付；显式继续后仍使用原收据和预算。新建独立任务的跨任务采集与证据语义以原方案第 6 步进一步验收，不把本步的收据重放等同于跨任务复用。

## 审查中修复的问题

1. 严格资格判断返回 false 时，损坏的单帖可能掉入旧任务恢复分支。恢复排队现在以冻结 Run/admission 的单帖身份拒绝这种降级，拒绝时 Run、admission 和命令表不变。
2. 缺少协议标记可能让摘要直接返回空，完成分类也可能因此不调用摘要。摘要、继续分析、Worker 完成分类及公共恢复入口均已补齐拒绝路径；普通非单帖的旧行为保留。
3. 摘要最初只比较 admission 的目标 URL，而工厂比较完整采集合同。两者现在共用 `_requested_contract`，评论或媒体配置漂移也会被拒绝。

以上修复沿原函数完成，没有新状态机或备用入口。独立 code-reviewer 和 architect 分别审查，并在修复后复核。

最终代码审查 **APPROVE**，架构审查 **CLEAR**；没有剩余阻断项，结论仅覆盖本步。

## 验证内容

- 真实正式/临时规则确认 → admission → Worker → adapter → `AuditPipeline.run` → 原 factory/pool/ledger → 实际入库，triage_mode=off，搜索调用为零。
- 认证失败按旧策略 A/B/C 换号；空响应重试同一账号；账号 flock 忙走原等待；新 Pipeline、claim 接管及 Store 重建保留账本和收据。
- READ 后失去 claim 不入库；停止阻止重入；继续后不增加 READ。真实继续分析入口保留原目标、冻结参数及暂停状态，不把采集成功误记为审核成功。
- 目标、descriptor、预算、尝试阶段、admission 参数以及协议标记缺失/非法均有负例；摘要读取不改变账本或收据。
- 公共控制 API 四动作、重复键、队列取消、非法 marker；鉴权开启覆盖原 Worker 消费，鉴权关闭只验证 API 分派与幂等。
- 控制测试沿用旧 v1 离线执行器，使用明确的 parser 测试接缝，不把它当作真实 v4 冻结证明；真实 v4 证明由独立集成文件提供。鉴权关闭加启用准入的混合夹具未作为完整 Worker 场景验收。
- 最终定向组合：121 passed，其中新增准入/控制 61、单帖工厂 12、完整执行与恢复 28，普通恢复 Pipeline 20。
- 前 1–4 步目标识别、跨轮目标、冻结、详情采集及旧采集/分析控制：243 passed。
- 固定基线与修改后的核心回归均 208 passed、同样 2 failed；扩展账号/恢复/地域回归均 274 passed、同样 2 failed。

4 项既有失败逐项对照，节点与错误一致：旧删除测试缺 `risk_summaries_for_jobs`；旧预算实测被账号可用性条件阻断；旧 verification 策略断言与基线实际 action 不一致；旧 geographic runner 替身缺 `retry_check/root`。它们未被本步修复，也不能计为通过。

上述四组互不重叠，合计 **846 passed / 4 个基线既有失败**。这是本次选定范围的验证，不是整个仓库测试套件全部通过。

13 个相关 Python 文件语法检查和 `git diff --check` 通过。环境未安装 Ruff/Mypy/Pyflakes，未声称运行它们；本步未改前端，不执行前端构建。中间版本失败和被中断的诊断日志保留，但不作为最终通过证据。

## 复跑与证据

在本工作树根目录执行：

```sh
MEDIACRAWLER_DIR=/Users/ext.wanghongtao6/Documents/Codex/development/douyin-empty-profile-text-20261202/crawler PYTHONDONTWRITEBYTECODE=1 /Users/ext.wanghongtao6/Documents/Codex/runtime/audit-main-local/venv-app/bin/python -m pytest tests/test_single_post_admission.py tests/test_single_post_recovery_contract.py tests/test_single_post_recovery_pipeline.py tests/test_ordinary_recovery_pipeline.py -q
```

完整证据目录：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/single-post-recovery-20261203/`。正式对照使用 `baseline.log` / `current-final-core.log`、`baseline-extended.log` / `current-extended.log`；最终定向测试使用 `final-targeted.log`；前序回归使用 `prior-steps-regression.log`。失败对照见 `baseline-comparison.json`，静态检查见 `static-checks.json`。

独立审查见该目录的 `code-review.md` 和 `architecture-review.md`。下一步仍是原计划第 6 步：任务级证据隔离、审核与报告绑定、实际审核范围及旧 UI 风格下的展示。公开入口在第 6/7 步完成前保持关闭。
