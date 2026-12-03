# 单帖调查第 6 步：任务证据、审核、报告和前端

日期：2026-12-03。应用基线 `41163e42ae055e0d1fd02245d47fa4d24595fdae`，爬虫基线 `ba5c9dd`；工作树 `codex/douyin-single-post-entry-20261202`。保留此前第 1–5 步改动，本轮未提交或部署。

**第 6 步本地实现及离线验收完成。独立代码审查 APPROVE，架构审查 CLEAR。公开 `DETAIL_EXECUTION_UNAVAILABLE` 仍保留，待第 7 步真实联调与发布验收。**

## 实现结果

同一个作品 A，可以在两个独立任务中得到两份不同证据。第一次任务的旧正文、旧评论及其审核结果/报告保持不变；第二次重新采集详情、互动、评论和媒体，依据第二次规则重新审核。作品 ID 继续作为平台身份和目标核验使用，不再用其共享审核状态跳过单帖采集，也不将作品 ID 当作任务证据身份。

本阶段采用用户接受的先稳定方案：每个独立单帖重新采集，不新增跨任务视频或中间产物复用。现有普通多帖任务的复用、共享证据、工作记录及历史恢复逻辑保留。

缺少或损坏本任务材料时，明确失败，不以历史评论补齐。媒体关闭、过滤、审核失败或部分完成时，报告仅描述实际取得的结果；没有画面审核结果或有效声音处理结果，不显示声画全部审核完成。

## 修改与复用

| 原有位置 | 本轮修改与复用 |
| --- | --- |
| `backend/audit_agent/ingestion.py` | 复用 contents/task_contents、领取事务、任务结果绑定和准备好的媒体校验。增加由已验证冻结 Run 建立的实例内单帖范围；单帖仅建立共享作品身份，不改写共享证据/审核状态；本任务缺证据不回退共享路径。无新数据库表或存储体系。 |
| `backend/audit_agent/pipeline.py` | 首次执行和继续分析在核实冻结配置后绑定原 IngestionStore；仍调用原分析与结果写入流程。 |
| `backend/investigation_creation/adapters.py`、`worker.py`、`ports.py` | 完成门禁复用同一成员选择与校验结果；核对目标、Job、规则 revision、正文和评论。报告创建接入原 runtime 的 source 参数；普通任务调用保持原样。同步接口声明。 |
| `backend/task_admission/legacy.py` | 原“继续生成报告”入口为 detail 传递已验证配置，支持冻结前失败后的恢复；不重采、不增加审核调用、不重置采集预算。 |
| `backend/reporting/integration_source.py` | 从本任务 raw 读取详情和评论，复用冻结配置及媒体绑定校验；核对结果所属 Job/revision/member 与证据一致性，沿原数据库快照机制冻结。 |
| `backend/reporting/integration_graph.py`、`r3_graph.py`、`presentation_projection.py` | 沿既有报告投影传递本次采集时间、互动快照、评论实收数、采集范围及实际审核范围。普通报告不增加单帖证据字段。 |
| `Audit_assistant/` 调查组件/类型及 `backend/api/historical_reports.py` | 沿原建议卡、确认卡、配置卡、配置抽屉及报告详情展示规范作品链接、指定一条、本次范围；刷新及历史卡保留目标。规范链接可打开原帖。归档类型允许可选 mode/post_url，没有另建历史归档流程。 |

没有新增号池、Worker、调度系统、重试循环、开关或依赖，没有修改爬虫。scope 是可信冻结配置的实例内绑定，不是第二份持久配置；所有本次调用入口都建立范围，未来新入口也必须遵守这一合同。

## 审查与联调中修复

1. 报告最初读取抖音接口原名 digg_count，但实际爬虫产物为 liked_count，已改用真实产物字段，0 保留为 0，未知不造零。
2. 最小普通报告/WAL 夹具没有完整 Job 表结构，初版投影扩大了普通 SQL 依赖；已恢复原普通 SQL，仅单帖执行附加读取与校验。
3. 报告恢复实际在原 legacy dispatcher 中，漏传可信配置会阻断冻结前重试。已修复原调用点，并用真实准入调度和真实 runtime checkpoint 分别验证。
4. 仅凭转写完成不能证明画面审核完成。现在要求媒体确有请求、非空视频结果、有效声音完成状态、非空且完成的 segment_reviews/library_reviews，且无审核缺口。正文/评论部分失败也不宣称全部完成。
5. 前端补规范目标链接，截图改用 testInfo.outputPath，去除个人机器目录依赖。

以上发现均已复核关闭。两路独立审查覆盖31个改变文件及直接调用边界，无剩余 HIGH/CRITICAL 或架构阻断项。

## 验证矩阵

- 同 A 两次独立任务：真实确认、准入、Worker、采集适配、入库、领取、审核结果持久化到报告快照；分别读取 first/second 评论，第二次互动数改变，第一次 raw/结果字节不变。
- 同 A 两份报告：使用既有报告 runtime 生成两份不可变报告；已发布报告的问答读取器分别得到旧/新评论，旧报告不随第二次更新。
- 普通任务与单帖先后、并发写同 A：单帖材料不发布为共享可复用内容，已有普通共享 raw/结果/状态不被覆盖；独立 Store 的领取互斥。
- 缺 raw 路径/文件、跨任务材料、错目标/评论父帖、错媒体来源、旧规则 revision、历史评论结果：阻止审核或报告，禁止共享回退。
- 审核失败只改变本任务；同任务恢复保留证据、原收据及预算；报告冻结前失败恢复同一个 generation/version，不重复采集或审核。
- 媒体开/关、过滤后无视频、只有 ASR、空画面、规则审核缺失、供应商缺口、评论部分失败：显示与实际结果一致；完整声画及确认无音轨的正例通过。
- 前端旧组件390/1280宽度检查：目标链接可读可打开、无横向溢出，刷新/多轮历史目标独立，单帖参数显示冻结生效值；普通调查保持原交互。

## 测试结果及限制

| 范围 | 结果 | 证据 |
| --- | --- | --- |
| 单帖证据/审核/报告、恢复及普通 ingestion/领取回归 | **143 passed** | `final-targeted.log` |
| 普通报告、WAL、不可变快照、地域报告、投递及供应商闭合 | **78 passed / 3 个基线同失败** | `final-report-regression.log`；固定基线 `baseline.log` |
| 前1–5步识别/目标/冻结/采集/恢复及历史预览 | **334 passed / 10 个归档夹具缺失导致 setup error** | `prior-regression.log` |
| 实际报告恢复与原 task_admission | **55 passed / 1 个基线同失败**，其中5个单帖测试与首组重复 | `report-resume-regression.log`、`baseline-admission-failure.log` |
| 前端定向 | **71 passed / 1 个基线同失败**；最终修复后的新增7项再次全部通过 | `frontend-focused-final.log`、`frontend-baseline-focused.log`、`frontend-review-fixes.log` |
| 静态及构建 | 14个本步 Python 文件 AST、diff check、TypeScript typecheck、生产 build 通过 | `static-checks.json`、`frontend-build-final.log` |

后端上述四组去重为605项通过；4项既有失败及10项缺归档环境阻断未计入通过。不是全仓测试全部通过。

3项普通供应商闭合失败在41163e4基线同节点复现；旧 task_admission 删除测试替身缺 risk_summaries_for_jobs 也已独立基线复现。前端旧 analysisRecordsPage 静态源码断言在基线同样失败。10项历史演示测试需要固定归档数据库，本工作树未提供；没有构造假归档使其通过。另外报告 lane 对旧 evidence_times 用例的 WAL/immutable 失败也做了隔离基线复现，不计入上表。

尝试的前端全量测试因无关账号画布等待时间过长已停止，两个会话退出130，不计通过。构建存在原有大 bundle 提示；未为此扩大本轮重构。环境未运行 Ruff/Mypy，不声称完成这些检查。

测试使用隔离数据库、真实业务组件、离线 typed READ/路由替身和确定性审核/报告供应商。没有真实访问抖音或供应商服务，没有验证真实出口IP/VPN、远端续租和下载。这些留到第7步真实联调。应用与爬虫固定基线工作树在本轮后均保持干净。

## 复跑

在当前 app 工作树根目录：

```sh
MEDIACRAWLER_DIR=/Users/ext.wanghongtao6/Documents/Codex/development/douyin-empty-profile-text-20261202/crawler PYTHONDONTWRITEBYTECODE=1 /Users/ext.wanghongtao6/Documents/Codex/runtime/audit-main-local/venv-app/bin/python -m pytest tests/test_single_post_evidence_isolation.py tests/test_single_post_audit_pipeline.py tests/test_single_post_reporting.py tests/test_single_post_recovery_pipeline.py tests/test_triage_media_ingestion.py tests/test_triage_source_reuse.py tests/test_phase2_collection_resume.py tests/test_analyze_limit_ingestion.py tests/test_execution_commit_fencing.py -q
```

在 Audit_assistant 目录执行 `VITE_API_PROXY_TARGET=http://127.0.0.1:23999 npm run build`，该变量用于构建配置，不启动或访问后端。

证据目录：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/single-post-evidence-20261203/`。

- `step6-only.patch`：相对第5步工作树的本轮独立代码增量；`before-step6.patch` 保留此前改动。
- `step6-code-review.md` / `step6-architecture-review.md`：独立审查；综合结论 APPROVE + CLEAR。
- `frontend-390.png` / `frontend-1280.png`：修复后旧 UI 组件截图。
- 中间失败和修复前日志保留；最终通过以本节列出的最终日志为准。
