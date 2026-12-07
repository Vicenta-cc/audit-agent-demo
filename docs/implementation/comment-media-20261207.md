# 抖音评论媒体实施与验收记录（2026-12-07）

最新范围：用户明确不再要求定位空评论统计补丁，直接使用077c0fe；仅开发抖音，小红书保持原流程。实现已接入隔离分支，尚未完成生产发布验收；未部署、未修改运行配置、未批量重跑历史任务。

## 基线与提交

分支 `codex/comment-media-20261207` 从干净的 `077c0fe1688f0ca86fca675b36f60a3b3f8084ef` 派生。聊天目录4ffddba及其未提交工作未被覆盖。Crawler未修改，runtime绑定的干净参考目录为 `development/douyin-creator-recovery-20261203/crawler`，版本 `a8cc731cd5e1cc5375af0cf80e4ba5c3e8b90fc6`。

空评论补丁检索属于历史记录，不再阻塞；真正无正文无媒体的评论保留077c0fe统计口径。新纯图评论不使用顶层local_empty。旧冻结任务缺评论媒体配置时不扩大审核范围。

主要阶段提交：3cd07e7/e896073/8a8f045解码；57c3b2a/4ec95ef/8001d60生产者交接及预算；d3f35f5/2eef484冻结视觉执行；e6191f4/4488e94/0684d12/069e33e/b7c5d15结果消费者；5e5f2ca任务内回执与融合；后续提交收窄为抖音并补回归。

## 已实现

- 原producer完成原帖required资源后准备评论附件，单独保存成功/失败manifest，不加入原required集合；下载器复用现有授权与传输。
- 静态图透明背景合成；GIF/动态WebP按实际时长含首尾最多9帧，严格3×3单图；容器完整性检查、有界两遍解码、源与输入hash校验。原视频默认4×4输出字节对照不变。
- 新冻结配置包含comment_audit规则、媒体提示词、visual_only、模型/网关、解码和请求预算。旧remote不支持单次尝试合同或路由与冻结配置不符时保留configuration_gap，不静默换线路。
- 审核消费者仅本地读取，零独立OCR/ASR；请求前持久记录次数，恢复不重置。成功文字/附件回执按输入依赖复用，内容变更拒绝复用，迟到响应受原执行权检查约束。
- 文字/媒体独立finding，部分失败不丢确认风险；top-K按父评论；融合仅选证据与归纳，返回的改判字段不覆盖原结论；程序恢复未入选的完整确认风险。
- 统计、报告冻结、账号风险结果索引、Hermes查询、collection筛选/比较/导出及现有评论卡片携带确认风险、失败和GIF范围。父failed不进入旧completed-risk分子。
- 小红书采集交接与评论审核入口显式排除媒体新路径；共享解码工具不代表已开发小红书业务。

## 预算（冻结安全上限，不是生产容量承诺）

| 层 | 数值 |
|---|---|
| 每附件下载 | 累计8MiB、30秒、最多2次；失败传输计数 |
| 每帖/任务 | 100/600附件；任务累计512MiB |
| 每附件解码 | 源20MiB、单帧1600万像素、两遍累计2.56亿像素、500源帧、15秒合作式检查、输出8MiB |
| 每附件视觉 | 最多2次实际客户端请求（结构修正与临时失败共用）；90秒总窗口；输出3000 tokens；提示词12000字符 |
| 并发 | 每个帖子内附件串行；跨帖沿原analysis容量，不新增全局锁/线程池；不宣称是供应商全局HTTP限额 |

下载8MiB小于解码源上限，实际交接仍以更小下载上限为准。Pillow单帧C解码不能被合作式时限抢占，不能宣称恶意媒体硬CPU时限已满足。

## 验证证据

解释器使用现有 `runtime/audit-main-local/venv-app/bin/python`（Pillow12.3.0，WebP可用），无新增依赖。

- 集成回归：**344 passed，1 skipped**，包含媒体新路径、融合、文字失败隔离、视频、triage/geographic、上传、并发及原任务恢复。见 `reports/comment-media-implementation-20261207/integrated-tests-final.txt`。
- 账号准入单独回归：**51 passed**。仅补旧测试替身缺失的risk_summaries_for_jobs接口，生产账号/调度代码无修改；使用正确MEDIACRAWLER_DIR指向a8cc731。见 `admission-tests-final.txt`。
- 最新抖音范围/媒体/融合/比较回归：**112 passed**，见 `douyin-scope-tests.txt`。最终边界修正后媒体、融合及collection回归 **81 passed**，见 `final-targeted-tests.txt`。
- 前端typecheck与Vite构建通过，见 `frontend-build-final.txt`。构建仅设置进程内VITE_API_PROXY_TARGET，未启动/更改服务；存在既有大bundle警告。
- 正常报告发布→原子SQLite冻结快照→Hermes风险查询集成已验证父failed保留子风险。视频旧4×4拼图JPEG字节一致。
- 固定替身并发/0、20静态、20GIF、100、600资源测量见 `docs/validation/comment-media-20261207`。这是本地执行开销测试，预处理输入复用，不是真实吞吐、完整三用户scheduler验收或600次解码负载。
- 历史失败日志保留，不能把修复前日志当最终结果。曾发现并修复旧ready多出None字段、Qwen默认调用shape、报告过滤父失败等回归。Python语法/diff检查通过；现有环境无ruff/mypy/flake8，未擅自安装。

## 尚未通过的发布验收与具体限制

1. **普通非triage/geographic路径**：原实现没有不可变的原帖required媒体就绪回执。有required时评论附件明确保存budget_deferred/post_required_not_ready；不把原帖下载前移，不改账号/采集时序。无required且原合法route可用时可准备。triage/geographic已有required交接的路径接入完整。不能声称所有抖音入口均已全量审核媒体。
2. **trial路径**：原父预算缺安全余量只读接口，评论附件保守deferred，不消耗父停止额度，不改路由/额度规则。
3. **真实抖音样本缺失**：runtime输出中找到远程评论图片引用，但没有对应本地动画附件或人工标注；用户也确认暂时没有样本。没有重新下载/采集，没有把原帖图/视频帧/合成九宫格当评论真实样本。调查见 `reports/comment_media_p4/real-sample-availability.json`。小红书已移出范围，不再作为验收依赖。
4. 真实qhose风险命中/遗漏、token及耗时、完整三授权用户混合任务、CPU/内存/磁盘/账号持有与排队时间对照仍未完成。既有固定模型测试不能替代。
5. 远程模式需要支持新能力声明的inference server；本轮未部署。旧服务会安全保存缺口。

因此：P1–P3已有可审查业务实现与回归，P4仍是部分验证，不宣称生产可发布。保持账号选择/绑定/轮换/锁/租约/释放时机/路由授权/准入/调度规则及原文字/图片OCR/视频OCR-ASR行为；没有补审按钮、队列、新任务或报告后改写。
