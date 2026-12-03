# 单帖调查第 4 步：共用详情采集与准备

日期：2026-12-03。应用基线：`41163e42ae055e0d1fd02245d47fa4d24595fdae`；爬虫基线：`ba5c9dd`。工作树延续 `codex/douyin-single-post-entry-20261202`，保留第 1–3 步改动。本步不修改 MediaCrawler。

## 阶段边界

本步接好 Pipeline 的单帖采集分派、共用详情恢复封装及本 Job 证据准备，在隔离数据库中使用真实 CollectionRecoveryRunner、账号池、操作锁和账本验证换号与重试。

**还不能从生产页面启动完整单帖任务。** 原方案第 5 步才扩展 admission、worker、ordinary recovery factory 的 detail 资格和冻结合同；目前这些入口仍限定搜索任务，`DETAIL_EXECUTION_UNAVAILABLE` 继续保留。没有合法恢复执行器时，Pipeline 明确返回恢复未启用，不进入旧搜索或账号轮换兜底。不能只删除前端/资源服务门禁来开放本功能。

本轮没有真实访问抖音，没有启动公共 Worker，没有部署。测试中的平台生产者以带身份的终态收据模拟接口返回，账号领取、恢复决策、路由生命周期和持久化账本使用原实现。

## 修改及复用

生产改动仅在 `backend/audit_agent/pipeline.py`。

1. 将关键词精采内部已有的 runner 详情读取提取为 `_read_detail_with_recovery`，两个调用方共用。账号、认证状态、路由和尝试目录继续由现有 runner 提供；保持 `stream_items=False`、`content_callback=None`，媒体准备在路由关闭前完成。
2. 普通精采保留原 `ordinary:detail:` 工作 ID 计算、descriptor、参数、预算和进度。无 runner 的旧详情路径及外层 route → prepare 时序不动。
3. 新增 `_run_single_post`：从冻结的规范链接取得数字字符串 ID，只调用详情，空 `source_keyword`；核对单帖合同与冻结评论/媒体/并发/速率参数。没有搜索、主页或候选打分，不因共享数据库中已有审核记录而跳过。
4. 单帖校验唯一目标、来源关键词、评论归属与媒体类型。当前正向接受 `aweme_type=0` 且存在生产者输出的视频播放地址；图文、图片字段冲突、未知类型或缺失视频元数据均拒绝。关闭媒体也不跳过类型校验。这是当前保守支持范围，不将封面或 `/video/` 链接当作视频证明。
5. 沿用 `_prepare_triage_delivery` 建立本 Job 的 `triage_media_binding`、精确尝试目录与来源信息，再走原批次入库。成功收据重放也重新核对输出和绑定；不同 Job 重新采集，同 Job 复用权威完成收据。
6. 明确的非视频结果不准备媒体：正常结算已成功的外部 READ，再抛出具体业务拒绝。重放仍拒绝，不重新请求、不留下未知账号操作。真正的媒体准备失败继续使用原 pending/reconcile 行为。
7. 读取完成后收到停止请求，使用原 `RecoveryDeferred` 分支，保留成功收据并阻止新交付，避免落入通用失败分支。

没有新号池、Worker、重试循环、调度器或预算。没有修改普通调查工作记录、历史合同、恢复预算公式或数据库 schema。

## 测试

新增 `tests/test_single_post_collection.py`；在 `tests/test_ordinary_recovery_pipeline.py` 增加普通详情身份基线及单帖无执行资格测试。

- 真实 runner/pool/ledger：认证失败、验证失败、空响应后按既有策略换号/重试，每次请求同一 ID；成功重放不增加 READ。
- 冻结参数：评论开关、条数、楼中楼、媒体和并发/速率参数实际传入 adapter；变更请求不能替换冻结合同。
- 输出边界：错误目标、额外内容、错误平台、外来评论、图文、未知类型和缺视频元数据不准备、不交付。
- 真实媒体准备：用 ffmpeg 生成有效本地 MP4，经过生产准备及 ready.load；缺失/损坏视频不交付，重复恢复不盲目重读。
- 证据隔离：真实准备函数及 IngestionStore 联测，同帖两个 Job 保留各自正文、评论和绑定，先前证据文件字节不变；关闭媒体不下载。
- 并发与停止：失去 claim 时零启动；路由关闭后收到取消不交付；单帖无恢复资格不进入任何 crawler 方法。
- 普通详情 golden：固定 `词A/one` 的历史 work_id 和完整 descriptor，重放不改账本、不重评分或重复交付。

首轮基线与修改后均 **118 passed / 同样 6 failed**。5 个失败来自旧媒体测试的 JobStore 替身缺少 `author_profile_url`，另 1 个旧预算测试在账号可用性前置条件失败。账号/恢复/完成边界广范围测试两边均 **288 passed**。本轮新增单帖测试 **51 passed**；包含普通恢复文件的独立复测 **71 passed**。

最终组合回归：**406 passed / 6 failed**，失败节点与错误内容经程序比较与固定基线一致。独立代码审查 **APPROVE**，架构审查 **CLEAR**，均限定第 4 步。三个 Python 文件语法编译及 `git diff --check` 通过；环境没有 Ruff/Mypy/Pyflakes，未声称执行相应工具。本轮未改前端，未执行前端构建。

首次基线未设置 MEDIACRAWLER_DIR 的日志仅作为环境诊断保留；上述有效对照使用固定 `ba5c9dd` 爬虫路径。完整最终组合命令包含本步采集、多帖详情、媒体入库、预算以及前 1–3 步目标/冻结回归，见验收记录。

## 复跑

在应用工作树根目录，使用已有运行环境，无新增依赖：

```sh
MEDIACRAWLER_DIR=/Users/ext.wanghongtao6/Documents/Codex/development/douyin-empty-profile-text-20261202/crawler PYTHONDONTWRITEBYTECODE=1 /Users/ext.wanghongtao6/Documents/Codex/runtime/audit-main-local/venv-app/bin/python -m pytest tests/test_single_post_collection.py tests/test_ordinary_recovery_pipeline.py -q
```

完整日志和审查记录：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/single-post-collection-20261203/`。

第 5 步必须一起接通单帖准入、worker/factory 资格、单个工作单元的冻结预算和恢复摘要，并验证完整任务等待、取消、重启与成果交付。本步的 helper 测试不能替代这些整任务验收。
