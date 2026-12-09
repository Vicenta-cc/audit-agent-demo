# V2 最终独立复审与停止点

结论：**REQUEST CHANGES；Architectural Status: BLOCK。最终交付未通过。**

审查对象为固定App `d49a73bca7b1c6b062c8868a42902ebe67e7a193`、Crawler `a36f5f56084ed8a2eb71857f6bc8c8384932f22b`，以及最终冻结的测试代码。与 `f1780da` / `a8cc731` 比较的57个Python文件摘要全部匹配。两个独立lane分别从干净上下文启动，复审完整范围和组合证据，没有用作者自审替代。

## 两条独立结论

| Lane | 独立证据 | 最终结论 |
|---|---|---|
| code-reviewer | 全部冻结文件、调用链、基线函数比较；独立125项边界回归；核验177项SQL、62项Crawler及14项共享helper收据 | 1 HIGH，REQUEST CHANGES |
| architect | 模块边界与组合调用链、基线drain比较、地域正式证明桥；独立67项组合回归 | BLOCK |

静态组合审查没有发现足以推翻 A—D 的新矛盾：晚签发Route、精确启动拒绝证明、同账号绑定、窄SQL重试与provider/持久化分界可以保留。地域测试纠正保留正式runner的隔离、通知与证明前提，不将verification一概放行。以上仅支持这些局部判断。

## HIGH：真实浏览器清理阻断正常任务

位置：`backend/audit_agent/crawler_route.py:2534`。

`final-six-groups-15` 正常第二轮两路已发布，第三路在真实 asset browser graceful close 后的进程组清理中抛出 `PermissionError`。路径为 `close_asset_browser_child:1670 → RouteReceiptPipe._drain:1532 → _stop_probe_process_group:2534`；资源层保留失败清理，账号层转为 `AccountOperationPending`，恢复runner进入 `original_operation_pending`。该路仅有两次READ，继续心跳但没有后续发布。

此处安全停等是正确保护，不能为完成业务而清pending、释放锁或重放UNKNOWN。实际正常三用户连续三轮未达到，故属于交付阻断，而不是通过的“安全反例”。

独立比较确认 `_stop_probe_process_group`、`RouteReceiptPipe._drain`、`close_asset_browser_child` 和 bundle `_close_handles/close` 与 `f1780da` 相同；信号调用源自 `5a81f41b`，graceful close源自 `c186cb8c`。`start_asset_browser_child` 本轮仅新增 `require_issued()`。这说明清理实现来自基线，没有证据表明 A/B 新增了错误信号路径。

但尚无同条件基线复现，也没有失败瞬间的组成员、UID和原始errno。只能确定本次在父端已认定leader退出后又进入信号分支；不能推断当时已无后代、错误的操作系统成因，或完全排除组合时序影响。原始诊断只保留异常类型与结构化stack frames，不能凭 `PermissionError` 编造errno。

最强反对阻断的理由是“代码来自基线，且安全保护生效”。这支持保留阶段成果、避免扩大V2补丁，却不足以批准交付：真实浏览器清理是本次完整链路的实际依赖。

## 最小后续范围：先诊断，再决定是否修清理边界

本节是范围评估，不是新增生产补丁已经获准或已经实施。按用户“安全前提不成立或需扩大范围先报告”的约束，本轮停在保留测试、证据及文档；不继续扩大生产修改。

1. 在全新私有Profile复现单个真实helper启动、使用、优雅退出和drain，记录PID/PGID及启动身份、leader返回码、组成员及UID、信号调用前后状态和原始errno。先做基线/候选同条件比较，避免用全链反复重跑碰运气。
2. 根据实证区分“已可靠确认全部停止”与“仍有活进程但发送信号失败”。如确需生产修复，只调整原 `_stop_probe_process_group` / close-drain 的结束确认与信号顺序；不新增通用恢复框架、持久化状态或跨账号重试。
3. 不可改变：Route/claim身份、账号/Profile/进程互斥、资源结束证明、原预算、取消/失权fence；信息不足继续fail closed。不能简单捕获PermissionError当成功，也不能只看leader退出就标记整组drained。
4. 修复候选必须同时覆盖正常退出、leader退出但后代仍活、信号拒绝且仍活、检查失败、身份不匹配、重复close及owner-only清理；有可复现失败先锁定反例，独立审查后再冻结源码。
5. 重新完成全部六组：正常30秒心跳三轮、合法换号、UNKNOWN隔离、新账号慢速；每组完整媒体证据和唯一报告身份检查。阶段回归、首轮成功和开发smoke都不能替代剩余组。

本轮没有整体回退依据，也没有“加一个重试分支即可”的证据。保留A—D与已修业务能力，将后续工作限制在真实浏览器结束证明这一明确边界，再以完整验收决定交付。

## 证据与工作区

完整路径根：`/Users/ext.wanghongtao6/Documents/Codex/acceptance/comment-media-v2-isolated-20261209`。

- `final-browser-drain-blocker.json`、`final-acceptance-blocker.md`：阻断、已知/未知诊断项及边界。
- `final-six-groups-15/receipt.json`：退出2；第一轮通过、第二轮中断，后四组未执行。
- `final-acceptance-test-index.json`、`final-frozen-python-sha256.json`、`final-freeze-reverification.json`：测试配置和冻结摘要。
- `final-root-regression-receipts.json`：各独立/主审回归原命令、退出码和JUnit摘要。
- `final-session-binding-verification.json`：主审以只读SQL核验已发布5个结果的精确跨库身份；明确排除未发布一路，不构成最终PASS。

原项目和整合基线未修改；D之后只有测试与文档变动。没有部署、重启、共享依赖变更、真实账号操作或历史任务处理。详见 [最终验收记录](comment-media-v2-final-acceptance.md)。
