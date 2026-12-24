# V2 包 D：模型与持久化边界验收与独立审查

基线为包 C 的 `c104b97a0df98f52e6fe1523290c4e6ef3589b94`，Crawler 保持 `a36f5f56084ed8a2eb71857f6bc8c8384932f22b`。本包没有部署、重启、真实账号或历史任务操作。

## 范围

生产变更仅限 `backend/audit_agent/pipeline.py`、`backend/reporting/errors.py`、`backend/reporting/qwen_report_client.py` 和 `backend/reporting/graph.py`。审核领取、模型执行、结果保存分别处理；报告 exchange、model-step、事件、checkpoint 和最终发布保持各自边界。存储错误不冒充模型失败，不触发 JSON/语义修复。没有新增跨调用 graph 重试，没有改变 Store、Worker、Adapter 或独立 checkpoint 存储实现。

新增审核/报告边界测试由实施 lane 编写；checkpoint 和精确 generation/version 身份测试由另一 test-engineer lane 独立编写。审查由干净上下文的 code-reviewer 与 architect 双 lane 完成，作者不替代独立批准。

## 首轮冻结与验收

验收根为 `/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。首轮八个 Python 文件摘要、命令、JUnit、实际退出状态分别记录在 `d-frozen-python-sha256.json`、`d-verification-index.json` 和各运行目录。返修时保留首轮副本，不覆盖失败记录。

- `d-native-green`：167 passed。
- `d-pipeline-regression`：224 passed、15 个夹具设置错误；原因是隔离环境缺明确的 `FFMPEG_PATH`，该组不能整体计为通过。
- `d-report-regression`：195 passed。
- `d-checkpoint-final-02`：22 passed。
- `d-upload-final`：15 passed，使用已存在且只读的固定 ffmpeg 路径，关闭上项 15 个设置错误。
- 首轮累计 523 个去重主测试节点通过；去重与覆盖核对见 `d-root-verification.json`。

checkpoint 测试使用真实 SqliteSaver、Cursor、SQL 与提交：覆盖模型步骤已保存及报告已发布两个窗口，区分原有等待内解除、原生 BUSY 逸出、实际提交后确认丢失。按完整步骤 fingerprint 统计实际 provider 调用，不以缓存命中替代调用计数。正式产品 Unified 报告 provider 为零；发布后的恢复核对原 generation/version，不启动新 generation。

身份反例覆盖空值、错 generation、旁支及其他任务，保留正式 Worker 对未发布 STARTED 的安全屏障。拒绝并安全停止不能计作自动连续性成功。

## 第一轮双独立审查：REQUEST CHANGES / BLOCK

代码 lane `/root/review_d` 核对八个摘要、AST、diff，并独立运行 `d-review-boundaries-01`：112 passed、5 subtests passed。发现 1 项 HIGH。

架构 lane `/root/architecture_d` 独立核对摘要、调用链及收据，结论 BLOCK。两者共同指出：单帖函数抛出的 `InvestigationCreationError`/`RecoveryWaitExhausted` 在 `consume_stream_queue` 中被通用 catch 吞掉，LeaseLost 仅退出，其他错误写 `analysis_stop_requested`；join 后只交接 Route 类异常，控制异常无法原样到达 run 外层。

限定修复为现有消费线程与 join 的异常交接，补真实 `stream_crawl_analysis=True` 的 ref/batch × LeaseLost/AdmissionError/RecoveryWaitExhausted 回归。保留线程清理、真实用户停止及普通审核失败隔离，不扩展 Worker，不增加重试。首轮通过的局部测试不能证明该窗口正确。

报告侧未发现同级阻断：显式 resume 不以旧 `recoverable` 状态为准入，既有普通 RuntimeError 后恢复测试仍有效。CanonicalReportSource 的 ValueError/TypeError 数据拒绝可能保留 `running` 标签；未发现其阻断既有显式恢复，作为观察记录，不据此扩大 catch 或增加重试。

## 流式返修与第二轮审查

返修仅改变 `pipeline.py` 与 `test_analysis_persistence_boundary.py`，其余六个 Python 文件摘要不变。consumer 交接明确控制异常；主线程保留原清理和 join，再优先重抛同一异常对象。未新增重试。

- `d-stream-red`：六个真实线程用例均在修复前失败，原因是原异常未抛出。
- `d-stream-final`：六个用例通过，覆盖 ref/batch × 三种控制异常；记录全部 `update_control` 调用，防止瞬时写入用户停止标志后再清除的假通过。
- `d-stream-regression`：214 passed，包括暂停、Route、普通失败、上传、ASR 和本包四个测试文件。
- 最终阶段化累计 593 个去重通过主节点，八个 Python 文件重新冻结；根 lane 独立核对见 `d-root-verification-after-stream.json`，不是一次全量运行的计数。
- 代码 lane 独立增量复跑 `d-review-stream-final-01`：70 passed，八个摘要与 AST 匹配、diff 检查通过，原 HIGH 关闭，结论 APPROVE。

架构 lane 独立增量复跑 `d-architecture-stream-review`：6 passed；核对借用释放、队列排空、禁止控制失败后继续入队、join 与外层传播，原 P1 关闭，结论 CLEAR。

## 最终结论

代码 APPROVE + 架构 CLEAR，本包批准。首轮 HIGH/BLOCK 及红灯记录保留；没有用局部通过替代缺失的线程证据。后续才进入最终三用户全链路验收。离线协议与 provider 替身测试不代表真实平台、模型及 ASR 的业务验收。
