# 单帖调查第 3 步：预览、冻结与数据库

日期：2026-12-03。应用基线：`41163e42ae055e0d1fd02245d47fa4d24595fdae`。工作分支：`codex/douyin-single-post-entry-20261202`。本工作树同时保留第 1–2 步尚未提交的改动。

## 范围与实现

本步完成后端的预览 → 确认冻结 → Run → Job 存储 → 冷读验证。生产环境仍保留 `DETAIL_EXECUTION_UNAVAILABLE`，尚不开放单帖任务执行。本步没有改前端样式、MediaCrawler、Worker、号池、出口 IP、账号续租、换号、重试或恢复预算。

| 原有模块 | 本步改动及复用方式 |
| --- | --- |
| `investigation_creation/contracts.py` | 为当前 V4 冻结合同补充 detail execution；目标只放在 `execution.post_url`，纳入原有配置哈希。约束抖音规范作品地址、采集及审核上限 1、无关键词/主页/地域召回。普通模式不序列化新字段，V2/V3 不接收 detail。 |
| `investigation_creation/resources.py` | 单帖预览有效 `max_notes/max_total_notes/analyze_limit` 均为 1；正式与临时规则均进入原 `resolve_ruleset_execution`，沿用统一设置、账号有效性和规则编译。 |
| `investigation_creation/adapters.py` | 原 resolver 传递作品目标；原 `ensure_job` 将目标写入 `effective_config` JSON；旧版 policy resolver 明确拒绝 detail。 |
| `investigation_creation/store.py` | 在现有确认事务和 revision 校验中，核对持久化目标、冻结 execution、传入 resolved configuration 一致；任一输入涉及 detail 都检查模式，防止普通任务被替换为单帖。 |
| `audit_agent/job_store.py` | 仅 detail 从原有 `effective_config` 投影 `post_url`，不新增表/列，不从当前草稿或历史任务补目标。 |
| `investigation_creation/frozen_preview.py` | 原冻结预览从 Run 的 execution 恢复作品目标，不读取可变规则或全局设置。 |

原有 `verified_job_configuration` 逐字段比较机制直接检查新增目标。Job 缺少目标或目标被改写时拒绝继续，不静默修补。普通 search/creator 的工作记录与历史恢复逻辑不改。

## 验证方法

新增 `tests/test_single_post_execution_contracts.py` 和 `tests/test_single_post_freezing.py`。使用真实 service/store/SQLite/Job adapter，正式和临时规则均验证；仅在隔离测试夹具中过滤 `DETAIL_EXECUTION_UNAVAILABLE`，不绕过账号、规则、版本与数据库事务校验，不启动 Worker。

覆盖目标包含：预览及冻结数量一致；目标参与配置哈希；旧 revision 不能确认；重复确认和 Job 创建幂等；事务拒绝 A→B 篡改及普通任务→单帖注入；数据库重开和 Job 重建保留 A；缺失/篡改目标失败；冻结预览不读取可变资源；生产阻断仍有效。

普通 search/creator 使用固定 `41163e4` 原代码实际创建 Run 和 Job，保存完整快照、execution、effective_config 与 config_hash，逐项与修改后对照。夹具位于 `tests/fixtures/single_post/step3_baseline_41163e4.json`。

原方案的“全局数量 10/100”按实际合同修正为 10/30：当前 `MAX_SUPPORTED_INVESTIGATION_POSTS` 为 30，100 原本就不可保存。增加 100 拒绝测试，不为单帖扩大普通任务上限。

## 验证记录

广范围回归首次运行：426 passed，23 subtests passed，11 failed。对未修改的 `41163e4` 复跑失败所在的 M3 文件：112 passed，11 failed；失败用例及错误一致，涉及账号有效性夹具和缺失的 `VerifyThenSuccessCrawler` 测试导入。本步不修改这些既有测试或放宽生产校验。

最终合并回归：**600 passed，23 subtests passed，11 failed**；程序比较确认，11 个失败节点及规范化错误内容与 `41163e4` 基线完全一致，没有新增失败。新增第 3 步测试 **67 项通过**。独立代码审查定向运行 **104 项通过**，结论 **APPROVE**；独立架构审查复跑新增 67 项，结论 **CLEAR**。

审查发现并修复两点：预览的 `analyze_limit` 同步固定为 1；事务校验也拒绝普通草稿被注入 detail resolution。两点均补充回归。8 个修改/新增 Python 文件语法编译和 `git diff --check` 通过；环境没有 Ruff/Mypy/Pyflakes，未执行相应静态工具。本步不改前端，未运行前端构建。

详细日志、`summary.json`、`static-verification.json` 和独立审查记录 `REVIEW.md` 保存在 `/Users/ext.wanghongtao6/Documents/Codex/acceptance/single-post-freeze-20261203/`。

复跑命令（在本工作树应用根目录）：

```sh
PYTHONDONTWRITEBYTECODE=1 /Users/ext.wanghongtao6/Documents/Codex/runtime/audit-main-local/venv-app/bin/python -m pytest tests/test_single_post_execution_contracts.py tests/test_single_post_freezing.py tests/test_single_post_contract.py tests/test_single_post_target_flow.py tests/test_post_url_resolution.py tests/test_task_settings.py tests/test_investigation_creation_m3.py tests/test_unified_draft_configuration.py tests/test_frozen_workspace_configuration.py tests/test_temporary_ruleset_execution.py tests/test_investigation_creation_conversation.py tests/test_investigation_draft_configuration_m3.py tests/test_creation_prompt_isolation.py -q
```

## 后续边界

本步通过不等于单帖采集/审核端到端已经上线。后续仍须按原方案接通现有详情采集及恢复封装，复用原号池、Worker 和调度，再验证真实采集、审核以及任务证据隔离。本步没有取消生产执行阻断，也没有新建调度分支。
