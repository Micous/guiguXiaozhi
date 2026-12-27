# 主体 Agent 整改 · 阶段性冻结与形态决策

> **冻结基线**：`8044e2e`（B8 完成，B0–B8 全部合入 `origin/main`）
> **冻结时间**：2026-12-27
> **依据**：《主体Agent生产化架构最终整改方案.md》§5 端到端生产验收矩阵、§6 停止条件、§7 真实上线边界、§8 最终阶段性完成定义；《上线迭代路线图.md》§0 形态 A/B/C 决策表。
> **结论**：**Phase 1–4（B0–B8）阶段性冻结，不继续为「更优雅」无限重构**；形态判定为 **A 已达且超出原 A 语义，B/C 由外部依赖决定，暂不启动 B9**。

---

## 1. 冻结范围与基线证据

| 批次 | 提交 | 交付物 | 停止条件 | 状态 |
|---|---|---|---|---|
| B0 | `657f42d` | 行为基线、流程图、验收矩阵 | 基线可重复 | 冻结 |
| B1 | `e94f459` | `RunContext` + 统一 deadline / 取消收尾 | 本地回归通过 | 冻结 |
| B2 | `bd98e34` / `723e63c` | `ModelRunner` / `LoopController` / `ToolCoordinator` | 事件顺序不变 | 冻结 |
| B3-1~3-4 | `2addb84` / `9d239ef` / `fa6ee0f` / `a0a1122` | 有界 IO、STARTED 强保证、终态语义、`RunFinalizer` | 取消/故障用例通过 | 冻结 |
| 第 0 步 | `f20ee9f` | 修复 9 条过期日期单测 | CI 绿 | 冻结 |
| B4 | `5558dee` | Message ID / Turn ID / revision-CAS / `MemoryService` | 并发与重复消息通过 | 冻结 |
| B5 | `60b2c98` | HMAC 可信 key / `ProfileTaskManager` / 删除 tombstone | 跨用户与删除用例通过 | 冻结 |
| B6 | `a3efb84` | `ToolDefinition` 契约、注册期 fail-fast、启动守卫 | 契约校验全通过 | 冻结 |
| B7 | `72ac2ea` | `timeout_seconds` / 写超时 UNKNOWN / 结果契约 / `retry_decision` | 写故障注入通过 | 冻结 |
| B8 | `8044e2e` | `ContextService` / 信任级别 / 摘要角色 / 完整 token 预算 | 注入与预算用例通过 | 冻结 |

**冻结验证**（当前基线 `8044e2e`）：
* `compileall` 通过；`ruff check --select E9,F63,F7,F82,F811 xiaozhi/ tests/` 通过；
* **全量离线回归：1107 passed / 6 skipped / 1 warning / 27.03s / EXIT=0**；
* 冻结基线端到端真机冒烟（8095，审批开 + STARTED 强保证开，证据 `/tmp/freeze_verify_result.json`）：
  * 问候快路径 `0526ce1b…`：`agent_start → text_response → agent_end`，无 `llm.chat` span；
  * 知识问答 `fd6d0cc4…`：`retrieval` 正常，`context.assemble` `tool_schema_tokens=972`、`estimated=2631` vs 实际 `3158`（偏差 `+527` 已留痕）；
  * 工具查询 `79b86ca8…`：`tool_execute → tool_result` 完整，`retry_decision=never`；
  * 写操作审批门控 `7947da1f…`：`approval_required` 下发，`task_started_failed_write_total=0`；
  * 日志 `Traceback` / `ERROR` / `GeneratorExit` / `async generator ignored` 均为 0。

---

## 2. 端到端生产验收矩阵逐条对照（方案 §5）

| # | 场景 | 状态 | 证据 |
|---|---|---|---|
| 1 | 正常问答 | **已证明** | B8 / 冻结冒烟 `0526ce1b…`（请求、响应、持久化关联完整） |
| 2 | 连续工具调用 | **已证明** | B4 / 冻结冒烟 `79b86ca8…`（tool call/result 配对、Message ID 稳定） |
| 3 | 模型空响应 / 异常 | **已证明** | B1 / `test_engine_reliability.py`（重试不重复下发已输出文本） |
| 4 | 总预算耗尽 | **已证明** | B8 / 8094 真机 `47988868…`（明确拒绝 + `agent_end` + 模型 0 调用） |
| 5 | 客户端中断 | **已证明（内部）** | B3-3 / `test_b3_3_terminal_state.py` + 6 次连续取消真机；写操作远端结果仍依赖对账（#14） |
| 6 | 两次相同消息 | **已证明** | B4（按 `message_id` 幂等，相同内容不同 id 均保留） |
| 7 | 并发同一会话 | **已证明** | B4（CAS 冲突重读合并、无丢失/乱序/错配） |
| 8 | 记忆存储故障 | **已证明** | B4（CAS 耗尽 `persisted=False` → memory 降级事件，不折算为任务 UNKNOWN） |
| 9 | 画像跨用户访问 | **已证明（本地认证态）** | B5（可信绑定 + HMAC fail-closed + BOLA 测试）；正式身份源属 B9 |
| 10 | 画像删除 | **已证明（本地向量存储）** | B5（`PENDING → MYSQL_DELETED → COMPLETED/FAILED` + 重试） |
| 11 | 工具缺少权限 | **已证明** | B7（`permissions_required` 逐项校验，`missing_tool_scope`，Adapter 0 调用） |
| 12 | 审批参数被篡改 | **已证明** | Phase 2 / P0-02（按审批确认的 canonical args 执行） |
| 13 | 写工具超时 | **已证明** | B7 / 8092 真机 `1d8f7b1a…`（`UNKNOWN_NOTICE` + `reconcile_before_retry`，对账前不重放） |
| 14 | HIS 回执丢失 | **外部依赖** | 本地 HIS 可证明接口契约；真实医院 HIS 对账 Job 与 SLA 未接入（§7） |
| 15 | Prompt Injection | **已证明（代码侧）** | B8（摘要不升 System、不可信资料块、系统提示词可信边界；执行权限由执行器兜底） |
| 16 | Token 接近上限 | **已证明（估算口径）** | B8（工具 schema + 协议 overhead + 模型窗口余量；估算偏差可观测） |
| 17 | 回放 | **已证明** | B1/B4/B8（`run_id` / `turn_id` / `message_id` / `tool_exec_id` / `approval_id` / `ContextManifest.replay_key` 贯通 trace） |

**结论**：17 项中 **16 项代码侧已证明**，唯一未完成项 #14 属真实 HIS 外部依赖，不是代码缺陷。

---

## 3. 最终阶段性完成定义复核（方案 §8）

| 条件 | 判定 | 依据 |
|---|---|---|
| `AgentEngine` 只做编排；Loop / Model / Tool / Context / Memory 单一职责 | **达成** | `engine.py` 仅编排与消息转换；`engine_phases.py` 全为委托壳与短路/策略 helper；7 个独立协作者 |
| Run / Turn / Message / ToolExecution / Approval / BusinessOperation 身份关联稳定 | **达成** | `RunContext` + `TurnState` + B4 确定性 `message_id` + `tool_exec_id` + `approval_id` |
| Loop 处理正常、预算耗尽、模型/工具故障、取消与崩溃 | **达成** | B1/B3-3/B7/B8；终态优先级与 `finally` 幂等收口 |
| Memory 消息不丢/不乱序/不误去重；画像可信身份与删除状态完整 | **达成** | B4/B5 |
| Tool 契约字段全部兑现；审批、幂等、timeout、retry、UNKNOWN 一致 | **达成** | B6/B7；`ensure_tool_contracts` 启动守卫无条件生效 |
| Context 不提升信任级别；Token 预算覆盖真实模型请求 | **达成（估算口径）** | B8；估算偏差已留痕，待 tokenizer 校准 |
| 身份与权限体系完成生产接入，跨用户/跨患者隔离验收通过 | **未达成（B9 后置）** | 当前为 bootstrap JWT 过渡身份源；正式 OIDC / 统一 permission policy 未接入 |
| 端到端回归与部署环境验收通过，无未解释状态丢失或重复副作用 | **达成（本地环境）** | 1107 passed + 双实例/隔离实例真机；部署环境验收属 §7 |

---

## 4. 静态复核要点

1. **职责边界**：`engine_phases.py` 仅保留 `_prepare_messages` / `_chat_turn` / `_execute_tools` / `_finalize*` 委托壳、三处确定性短路（问候/医疗安全/科室守卫）与策略 helper；核心执行分别落在 `ContextService`、`ModelRunner`、`ToolCoordinator`、`RunFinalizer`、`MemoryService`；
2. **无主后台任务清零**：全仓 `asyncio.create_task` 仅存于 `xiaozhi/profile/tasks.py` 的 `ProfileTaskManager`（有界并发/超时/队列上限/shutdown 排空），无其他 fire-and-forget；
3. **写工具保护闭环**：`application.py` 无条件调用 `ensure_tool_contracts(tool_registry)`，4 个工具契约全合规，写工具 `['取消预约挂号', '预约挂号']` 与 `WRITE_TOOL_NAMES` 快照一致；`SecureToolExecutor` L0.5 scope + L0 审批 + L4 timeout/UNKNOWN 全部生效；
4. **生产门禁保持 fail-fast**（本地实测 `APP_ENV=production` 聚合报出 11 项不合规并拒绝启动，含 `permission_no_ui=allow`、弱口令、本地 HIS 替身、`storage_fail_fast=false`、`audit_fail_closed=false`、`pii_protection_enabled=false` 等）。`IMPLEMENTED_REAL_SLOT_ADAPTERS` 仍为空 —— **刻意保持，不得为了上线放宽门禁**。

---

## 5. 已知边界与不优先处理项

| 边界 | 影响 | 处置 |
|---|---|---|
| ~~token 估算偏差约 +20%~~（已于 `183df96` 校准） | 校准后真机偏差 <2%（如估算 3140 vs 实际 3114，偏差 −26，方向为保守高估），仍有 512 token 安全余量 | 已按真机 1.2 倍偏差校准 `estimate_tokens_approx`；详见《主体Agent整改-冻结后边界缺陷修复（检索超时熔断与Token校准）》 |
| ~~`milvus-standalone` 容器退出时 pymilvus 同步重试约 3.5 分钟~~（已于 `183df96` 限界） | 请求侧不再阻塞（2.5s 有界等待降级 + 熔断）；残余边界：被放弃的后台线程内 pymilvus 内部重试仍可持续数分钟才退出，线程数受熔断器约束 | 已加 `MilvusClient(timeout=2.0)` + 有界 IO `wait_timeout` + `rag_dense` 熔断器；后台线程残余重试边界见上述交付文档 §5 |
| 认证源为 bootstrap JWT 过渡方案、审批默认关（本机 `.env` 已开启）、无 OIDC | 不满足 B/C 上线身份要求 | B9 后置，等正式身份网关 |
| 真实 HIS 未接通、UNKNOWN 对账 Job 未部署 | 不满足 §7 真实患者上线 | 外部依赖；本地 HIS 只证明内部契约 |
| TLS / 密钥托管 / 备份恢复 / 合规评审 / 压测与回滚演练 | 不满足 §7 | 外部部署与合规事项 |

**按方案 §6 明确不做**：未经基准证明的缓存/并行/性能优化、微服务拆分、消息总线、分布式锁、大规模更换模型或 Agent Framework、纯为减行数的机械拆文件、真实 HIS 合同未到位前猜测医院端点。

---

## 6. 形态决策建议与解冻条件

按《上线迭代路线图.md》§0 形态表：

| 形态 | 定义 | 当前判定 |
|---|---|---|
| **A. 内网演示 / 教学演示** | Phase 0–2 + 明确标注 Mock 号源 | **远超达成**：Phase 0–9 代码侧 + B1–B8 生产化可靠性全部落地，且本地 HIS 替身明确标注、生产门禁拒绝以替身启动 |
| **B. 内部试用（员工/志愿者）** | Phase 0–5 + 部分观测集中化，可 Mock + 人工核对 | **代码侧已基本具备，缺 B9 正式身份源与部署加固**；若启动需先做 B9 与 §7 第 4/5 项 |
| **C. 真实患者上线** | Phase 0–7 全部 + 外部合规审批 | **不成立**：真实 HIS、UNKNOWN 对账 Job、OIDC、密钥托管、合规与压测均缺，无捷径 |

**建议决策**：**阶段性冻结在形态 A 的生产化代码基线 `8044e2e`**，停止以「更优雅」为目标的继续重构；把下一步从代码迭代切换为外部依赖确认与按需解冻。

> **冻结后基线更新（2026-12-27，形态 A 收口）**：当前代码基线已推进至 `183df96`（仅叠加
> 「稠密检索超时熔断 + token 估算校准」两项边界修复，B0–B8 架构与语义不变，回归 1123 passed）。
> 后续路线已选定 **形态 A 演示交付收口**：运行时保持冻结，仅维护演示脚本与演示文档（见
> 《形态A-演示剧本与交付说明》）。

**解冻触发条件（满足任一再启动对应工作）**：
1. **真实 HIS 合同 / 接口文档 / 沙箱到位** → 接入真实 slot adapter、UNKNOWN 对账 Job、释放预占与退号对账，并解除 `IMPLEMENTED_REAL_SLOT_ADAPTERS` 空集门禁；
2. **正式身份网关 / OIDC 与密钥托管到位** → 启动 B9（OIDC / Principal / Permission 全面整合 + 跨租户隔离测试）；
3. **出现真实缺陷或真机回归失败** → 按最小批次修复并复跑全链路回归；
4. **明确进入形态 B 内部试用** → 先做 B9 + 集中观测/审计 + 部署加固与故障演练。

> 冻结不是「已可真实患者上线」：生产门禁仍按设计拒绝启动，本地 HIS 与 bootstrap 身份只证明内部流程与接口契约。
