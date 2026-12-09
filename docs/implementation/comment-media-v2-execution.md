# V2 隔离实施记录

- 用户已于 2026-12-09 批准按 V2 隔离实施，A → B → C → D，每包独立验收与 code review。
- App 基线：`f1780daee4f90e56111493a50b199ef089428b3e`。
- Crawler 基线：`a8cc731cd5e1cc5375af0cf80e4ba5c3e8b90fc6`。
- 原 V2 文档按批准时内容保留；其顶部“仅生成文档”属于生成时范围，实施授权以本记录及用户最新指令为准。
- 禁止部署、重启、真实账号、历史任务和共享依赖变更。
- 验收根：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。
- 测试使用该目录 `run_pytest.py`：清空继承凭据，临时数据库/输出/Hermes，Python 外部网络访问阻断。
- 最终全链路为隔离夹具验收，不声称真实平台/模型/ASR业务验收通过。

## 进度

| 包 | 实施 | 验收 | 独立 code review | 架构审查 |
|---|---|---|---|---|
| A 资源准备/Route签发/WAIT | 已完成 | 332 项去重通过 | APPROVE | CLEAR |
| B 启动证明 | 已完成 | App336/Crawler92 去重；最终增量156通过 | APPROVE | CLEAR |
| C SQL事务边界 | 已完成 | 阶段化458主节点去重；返修89及子进程8通过 | APPROVE | CLEAR |
| D 模型与持久化分离 | 已完成 | 阶段化593主节点去重；返修回归214通过 | APPROVE | CLEAR |
| 浏览器drain局部修复 | 已完成，提交`d7906a3` | 原生反例红绿、边界及协议回归通过 | APPROVE | CLEAR |
| 最终三用户隔离全链路 | 六组完成（第17轮四组＋第18轮两组） | 18次执行：17发布、1次UNKNOWN明确用户停止；跨库核验PASS | APPROVE | CLEAR |

发现安全前提不成立或必须扩大范围时，先报告并停止相关推进，不通过降低安全规则或跳过验收解决。

## 最终验收开始前的缺口盘点（历史）

现有 donor 测试不能直接充当 V2 验收。最终必须补齐：

- 全成功正文图像、视频 ASR/OCR、评论文字/静态图/GIF；原 donor 的坏附件组单列。
- 三进程、三用户、正常 30 秒心跳三轮，每个 run 观察到实际心跳；高频故障组单列。
- 出口容量 2、HTTP 并发 1/间隔 2 的实际时间序列，以及合法换号后的原预算和已有结果。
- 按步骤记录 provider 调用，核对 Admission、报告版本、Run 和会话收尾；保留基线已有报告操作，具体以以下已确认契约为准。
- 已知可恢复故障继续与 UNKNOWN 安全停止分开计数；三用户一路 UNKNOWN 不得当作三路连续性成功。
- 独立 checkpoint DB 使用既有等待与安全中断，不通过重放 graph 解决验收失败。

测试辅助代码优先复用既有真实本地子协议与 Worker fixture。仅平台与外部 provider 使用确定性响应，不把离线协议进程称作真实平台浏览器验收。

## 包 A 验收结论

332 个唯一用例通过；原中断综合组的 105 项均由最终绿色组覆盖。完整 nodeid、命令和收据映射见验收根 `a-verification-index.json`，独立双轨审查见 [包 A 审查记录](comment-media-v2-package-a-review.md)。最初失败、中断收据保留，不计通过。未削弱过期出口拒绝、资源结束确认、续期 CAS 或 UNKNOWN 边界。

包 A 提交：`0562928`。包 B 在其上继续，Crawler 从固定 `a8cc731` 开始成对修改。参考补丁已选择性冻结在验收根 `donor-snapshot/`，逐文件摘要见其 `manifest.json`；冻结源用于审查/挑选，不代表批准整包移植。

## 基线契约差异：主动生成新报告版本

只读 `git show/git grep f1780da` 核实：`/api/tasks/{task_id}/retry-report` 仅接受 `report_generation_failed`，恢复原 generation/version；新调查轮次创建新 Run/Job；`R31ReportAdapter.generate` 对已有 generation 保留屏障。报告 GET API 没有“已发布同任务生成新版本”入口。底层 graph 多版本、归档输出库重建和专项角色修订不能冒充应用用户入口。

用户已明确选择“按现有基线保留”：保留失败恢复、新调查轮次及既有版本/归档契约；不在本轮新增“已发布同任务新版本”入口，不取消 fence，不把不存在的入口记为验收通过。V2 原正文保留以便追溯，此处记录发现并获确认的前提差异。

## 包 B 验收结论

独立审查先后阻断并修复两处“原账号重试”退化为隐式换号的竞争窗口。最终双轨 APPROVE / CLEAR；最新增量 156 项通过，阶段化完整证据及失败反例见 [包 B 审查记录](comment-media-v2-package-b-review.md)。Crawler 固定为 `a36f5f56084ed8a2eb71857f6bc8c8384932f22b`，没有部署。

包 B App 提交：`378c31188bdac2cfc1bb59927c9bb1eb9e8f1547`。C 在该固定提交上继续；生产实现与独立发布边界测试分别由不同 lane 负责，复审在最终冻结后进行。

## 包 C 验收结论

首轮双审阻断了上传投影中的隐藏连接，现已在原快照读取链传递当前writer解决。最终代码APPROVE/架构CLEAR，详情见 [包 C 审查记录](comment-media-v2-package-c-review.md)。持续BUSY耗尽预算保持安全停止，不计作连续性成功，不新增重试分支。

包 C App 提交：`c104b97a0df98f52e6fe1523290c4e6ef3589b94`。D生产异常边界与独立checkpoint/精确身份测试由不同lane负责；未发布报告自动重放保持禁止。

## 包 D 首轮审查阻断

代码审查与架构审查独立发现同一缺口：流式审核单帖路径重抛的控制异常，在消费线程仍被通用异常处理吞掉，主线程 join 后没有原样交接。首轮 523 个去重通过节点未覆盖该线程窗口，因此不能批准 D。限定返修为原消费线程及 join 的异常交接，补真实流式 run 的 ref/batch 控制异常回归；不扩大 Worker 或图重试范围。双独立复审通过前不进入最终验收。

## 包 D 验收结论

上述线程缺口已关闭，六个真实流式回归先红后绿、相关回归 214 项通过。代码 lane 独立复跑 70 项、架构 lane 独立复跑 6 项，最终 APPROVE / CLEAR。阶段化共 593 个去重主节点通过；范围、失败记录和证据见 [包 D 审查记录](comment-media-v2-package-d-review.md)。最终三用户验收在本包提交后开始。

包 D App 提交：`d49a73bca7b1c6b062c8868a42902ebe67e7a193`。

## 最终验收的隔离浏览器授权

用户随后明确允许启动真实浏览器。最终验收可使用测试专用 Profile、HOME/cache 和合成账号运行固定 Camoufox，仍禁止真实账号、历史任务及现有服务操作。外部平台和模型响应仍使用明确的测试替身；不将本轮称作真实平台业务交付。

媒体下载需要活跃浏览器上下文，原同步离线采集子进程退出后会调用正式 `start_asset_browser_child`。已停止绕开该前提的夹具路径，采用用户新授权允许的真实浏览器；不模拟已接受证明，不替换媒体 slot 或父端授权校验。资源预检在全新 Profile 完成固定浏览器启动、about:blank 脚本执行及真实关闭，收据为验收根 `browser-resource-preflight/receipt.json`，未修改共享依赖。

## 首轮最终验收阻断与停止点（历史，后续授权已继续）

冻结后的 `final-six-groups-15` 第一轮三用户全部完成完整审核；第二轮两用户发布，第三用户在真实浏览器 graceful close 后的进程组 drain 遇到 `PermissionError`，进入 `original_operation_pending` 安全等待。保留两次 READ 和心跳，没有为完成验收重发 READ、换号或清理 pending。精确中断本次私有 pytest，退出码2；第三轮、换号、UNKNOWN 和新账号慢速四组未执行，不能计为通过。

独立代码审查 `REQUEST CHANGES`、架构审查 `BLOCK`。相关 drain 函数与 `f1780da` 相同，但这只说明实现来自基线；尚无同条件基线复现和当时进程组/errno证据，不能断言系统成因或排除组合时序影响。按照用户“发现安全前提不成立或需扩大范围先报告”的要求，停止扩大生产改动。A—D阶段结果保留，最终交付不批准。

只保存测试与文档证据，不修改生产、部署、重启、真实账号或历史任务。详见 [最终验收记录](comment-media-v2-final-acceptance.md) 和 [最终独立复审及最小后续范围](comment-media-v2-final-review.md)。

## 追加授权后的闭环

用户明确授权对比基线、复现并最小修复浏览器清理。原生仅Z组反例在基线/修复前候选失败，`d7906a3`仅调整原清理函数的结束确认及信号顺序，双独立APPROVE/CLEAR。没有通用重试或新恢复状态；原事件唯一OS成因仍未被证明。

随后修正两处最终测试夹具问题：`ab36d2f`精确识别包装后的UNKNOWN并核验正式取消终态；`8531e04`提前导入真实API以保留同库依赖一致性。生产未再改动，两个修正分别经双独立审查。第17轮四个通过组与第18轮两个通过组构成明确的六组来源，原失败UNKNOWN不计入。统一只读SQL核验17唯一报告及1次UNKNOWN正式停止通过，详情见[最终验收](comment-media-v2-final-acceptance.md)。

既有业务、IP/续期/CAS、授权换号、原预算、账号/Profile互斥与UNKNOWN安全规则保留。延期范围仍为原V2约定的跨库resume重构、非初筛长borrow收缩、迁移、历史pending批量处理及新增等待UI，不因本轮验收继续扩展。

最终独立代码审查APPROVE、架构审查CLEAR，原唯一HIGH在本轮隔离交付范围闭环；无未解决确认缺陷。实际外部平台/模型/ASR业务及Linux真实浏览器验收仍未执行，不能以本轮fixture结果替代。没有部署、重启或真实账号/历史任务操作。最终结论与证据限制见[独立复审](comment-media-v2-final-review.md)。
