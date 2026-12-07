# 评论媒体实施证据（2026-12-07）

状态：P0 基线缺口阻断集成。仅独立解码与媒体校验合同已实现；P1–P4 未完成，不可发布。未部署、未更改运行配置、未重跑历史任务。

## 实际基线

- App 参考目录 `development/recognition-text-preview-20261204/app`：干净的 `077c0fe1688f0ca86fca675b36f60a3b3f8084ef`。
- 本分支 `codex/comment-media-20261207` 从该提交创建；没有把聊天目录 `4ffddba` 当作实施基线。聊天目录原有文档、实验、锁及 reports 未提交内容保持。
- runtime manifest `runtime/continuity-safety-acceptance-20261124/runtime.json` 指向上述 App；Crawler 实际指向 `development/douyin-creator-recovery-20261203/crawler`，干净的 `a8cc731cd5e1cc5375af0cf80e4ba5c3e8b90fc6`。用户提供的 Crawler 参考仓库当前 HEAD 为 `f0730e0`，本次没有修改它。
- 空评论统计补丁仍未定位。`backend/reporting/comment_statistics.py:49` 仍将 `local_empty` 统计为 pending。`00e9ff8` 仅改前端展示，不能作为统计补丁。
- 检索覆盖：全分支相关文件历史、120 个现存 worktree 的 tracked 未提交差异、参考目录及 runtime 的 patch/diff。没有找到明确补丁。未登记副本或未跟踪源码不在穷尽证明内。已向用户询问补丁提交/目录/差异；不猜测 pending、排除分母等语义。

## 独立实现与边界

- `backend/audit_agent/comment_media.py`：仅本地预处理，显式资源预算、源 hash 验证、静态透明背景合成、GIF/动态 WebP 按实际时长首尾最多9帧、3×3单图、抽样范围。没有下载、OCR、ASR或模型请求。
- `backend/audit_agent/video_processor.py`：原绘图器增加调用方显式 strict 参数，默认保持原行为；严格调用拒绝缺图/超容量，支持小数秒标签。
- `backend/domain/comment_audit.py`：冻结规则/短码、资源/帧引用及风险依据的纯校验。不是执行授权、持久化认证或视觉准确率证明。
- 新模块尚未被 pipeline、producer、配置冻结、报告或前端调用。未增加运行开关、依赖、队列或新任务。账号选择/绑定/锁/租约/路由授权/准入/调度未修改。

## 验证

运行解释器为现有 `runtime/audit-main-local/venv-app/bin/python`。Pillow 12.3.0，WebP 支持可用。

- 原评论/融合/统计四文件基线回归：47 passed，7 failed。失败原始输出见 `reports/comment-media-implementation-20261207/baseline-tests.txt`。失败涉及测试 SimpleNamespace 缺少 statistics、未发布报告读取、投影器缺 admission_store；运行发生在业务改动前，未修复为本次功能成功证据。
- 既有 review_pipeline、video_empty_risks、video_audit_diagnostics、geographic_media_readiness、triage_media_readiness、uploaded_media：159 passed，1 skipped。输出见同目录 `media-regression-tests.txt`。
- 最终联合回归：214 passed、1 skipped（新增组件55项 + 既有159项），见同目录 `component-tests.txt`。Python语法、diff检查及保护路径差异检查通过，见 `static-checks.txt`。现有解释器未安装ruff/mypy/flake8，未新增依赖；前端未修改，未执行前端构建。
- 视频默认4×4绘图与 `077c0fe` 原函数输出 JPEG 字节对照纳入测试；不代表整个视频/OCR/ASR端到端环境验收。

## 未满足的阶段退出条件

P0：缺确切空评论补丁、两平台已标注真实样本、真实模型质量阈值和完整下载/请求/任务预算测量。测试的 DecodeBudget 数值仅为局部测试候选，不是冻结生产策略。

P1：没有接入下载/producer交接/恢复尝试回执。解码时限为帧边界合作检查，不能硬中断 Pillow 单帧 C 调用；不能声称已满足恶意媒体硬时限。

P2：没有接入冻结模板与DTO/哈希、视觉客户端总请求预算、原任务持久化与媒体入口；没有改动原文字批审。

P3：没有接入文字+媒体finding、父评论top-K、融合不可改判、全量证据恢复及统计/报告/查询/前端。这些关键合同尚未验收。

P4：真实样本、direct/remote视觉、完整T01–T30有效项、三用户混合任务、0/20/100/600附件资源对照均未执行。合成解码测试及已有九宫格单图实验不能替代。

补齐基线后继续在此分支集成。当前不要部署或把组件测试通过表述为功能完成。

## 独立审查闭合

审查发现并修复：附件整体不可判断导致已确认子风险被丢弃（每finding显式可判断且校验通过）；Pillow容忍截断GIF（增加GIF块终止和WebP RIFF长度检查及截断拒绝测试）。容器检查不替代压缩流语义解码或真实样本验收。
