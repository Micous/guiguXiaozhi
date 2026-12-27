# 主体 Agent 整改 · B7 交付与验收：SecureToolExecutor / Timeout / UNKNOWN

> **冻结基线**：`a3efb84`（B6 ToolDefinition 契约与注册期校验，1074 passed / 6 skipped）
> **交付时间**：2026-12-27
> **文档性质**：Phase 3 / 批次 B7 交付物。落地《主体Agent生产化架构最终整改方案》
> Phase 3.2 与批次表 B7 行（SecureToolExecutor / Timeout / UNKNOWN）。

---

## 1. 目标与边界（方案 Phase 3.2 / 批次表 B7）

1. **`timeout_seconds` 真正生效**：由 `SecureToolExecutor` 用 `asyncio.wait_for` 强制执行，区分
   「执行前超时/确定失败」与「写操作结果不确定」；
2. **写工具超时 → `UNKNOWN`**：固定文案 `UNKNOWN_NOTICE` + `authoritative_status="UNKNOWN"` +
   `retry_decision="reconcile_before_retry"`，绝不直接重放写 Adapter；只读超时是确定失败，
   不制造 phantom `UNKNOWN`（B3-3 口径延续）；
3. **逐工具权限契约**：`permissions_required` 逐项校验，认证关闭时沿用一期行为；
4. **入参类型尊重 schema**：`_validate_generic()` 与归一化层不再把一切参数强制当字符串；
5. **结果契约与重试解释**：成功且可解析为 JSON 的 `ToolResult` 按 `result_schema` 做结构校验；
   `retry_policy` 由纯函数解释，只判定不执行重试；
6. **验收**：16 条 B7 专项护栏测试、全量回归、真机故障注入（8092 隔离实例）通过。

**明确不做**：实际自动重试与业务对账执行（本批只输出 `retry_decision`，对账属后续闭环）；
上下文信任 / summary / token budget（B8）；把 `asyncio.wait_for` 当成远端取消（本地等待超时
不代表服务端停止处理，因此写工具必须保持 `UNKNOWN`）。

---

## 2. 核心变更

### 2.1 `SecureToolExecutor`（`xiaozhi/security/secure_executor.py`）

按方案 §3.2 固定流水线在既有 L0–L4 上补齐 4 个执行层职责：

| 位置 | 变更 | 说明 |
|---|---|---|
| L0.5 | 逐工具 `permissions_required` 校验 | 认证开启时逐项比对 `ctx.principal.has_scope(s)`；缺任一 scope 即 `ApprovalRejected(missing_tool_scope)`，工具一次不执行，计 `tool_scope_denied_total`；认证关闭时跳过，保持一期行为 |
| L2 | `_validate_generic(tool_call, definition)` | 尊重 `ToolParameter.type`；仅声明 `string` 的参数坚持字符串，任意字符串值仍做 512 字符上限检查 |
| L4 | `asyncio.wait_for(tool.timed_call(...), timeout=definition.timeout_seconds)` | 写工具超时 → `ToolTimeout` + `UNKNOWN_NOTICE` + `authoritative_status="UNKNOWN"` + `timeout_seconds`；只读超时 → 确定失败文案；均计 `tool_timeout_total`；`asyncio.CancelledError` 原样上抛，交由 `ToolCoordinator.settle_cancelled_tool` 收口 |
| L4 后 | `validate_result_schema` + `retry_decision` | 写工具结构违规 → `authoritative_status="UNKNOWN"` + `result_schema_violation`，绝不宣称失败/回滚；只读结构违规 → `ResultSchemaViolation`；两者均计 `tool_result_schema_violation_total`；`metadata["retry_decision"]` 统一留痕 |

### 2.2 `result_validator.py`（新建，纯函数无 I/O）

* `validate_result_schema(result, definition) -> Optional[str]`：仅对 `result.success` 且
  `content` 可解析为 JSON 的结果校验顶层 `object`、`properties` 类型与 `required`；
  四个真实业务工具返回面向患者的中文文本（非 JSON），一律视为非结构化消息，不误报；
* `retry_decision(definition, result) -> str`：返回 `never` / `retry_safe` /
  `reconcile_before_retry`；写操作超时或 `UNKNOWN` 一律 `reconcile_before_retry`，
  只读仅在 `safe_idempotent` 且确定失败时给 `retry_safe`。

### 2.3 参数归一化按 schema 类型自愈（`xiaozhi/tools/argument_normalizer.py`）

发现并修复真实缺口：原 `_coerce_scalar` 无条件把 int/float 转成字符串、把单键 dict 解包成字符串，
导致 B7「非字符串 schema 类型」在 `normalize_arguments_by_schema` 里被自愈破坏（`integer` 参数
收到 `str` 而被 `validate_arguments` 拒绝）。现改为按参数声明类型决定自愈：

* `expected_type == "string"`（含旧版 `normalize_arguments` 与未知别名兜底）：保持
  `20261111 → "20261111"`、`{"date": "2026-11-11"} → "2026-11-11"` 的既有自愈能力；
* 声明 `integer` / `number`：保留数值原样；声明 `object`：保留单键 dict 原样；
  `boolean` / `array` 原样保留，交给 `validate_arguments` 与 `_validate_generic` 判型。

### 2.4 指标、权限常量与 span 留痕

| 文件 | 变更 |
|---|---|
| `xiaozhi/ops/metrics.py` | 新增 `tool_timeout_total`、`tool_scope_denied_total`、`tool_result_schema_violation_total` |
| `xiaozhi/security/principal.py` | 新增 `APPOINTMENT_WRITE_SCOPE = "appointment:write"`、`APPOINTMENT_CANCEL_SCOPE = "appointment:cancel"` 并纳入 `DEFAULT_SCOPES`，与真实工具 `permissions_required` 对齐；写操作仍需审批闭环，scope 不替代审批 |
| `xiaozhi/runtime/tool_coordinator.py` | `tool.execute` span 新增 `retry_decision`、`result_schema_violation`、`tool_timeout_seconds` 属性；`UNKNOWN` 写结果继续入 `state.write_results` 并计 `tool_unknown_total` |

---

## 3. 验收：单测（`tests/unit/test_b7_secure_executor_timeout.py`，16 条）

| 组 | 覆盖用例 | 结果 |
|---|---|---|
| 超时 / UNKNOWN | 写工具超时 → `ToolTimeout` + `UNKNOWN_NOTICE` + `authoritative_status=UNKNOWN` + `reconcile_before_retry` + `tool_timeout_total=1`；只读超时 → 确定失败、无 `authoritative_status`、`retry_decision=never`；`CancelledError` 原样透传 | PASS |
| 逐工具 scope | 缺 `ops:read` → `missing_tool_scope` 且 Adapter 不执行、`tool_scope_denied_total=1`；认证关闭跳过；scope 齐备放行 | PASS |
| 参数类型 | integer / number / boolean / array / object 端到端通过；字符串 512 上限与 string 参数判型保留；string 参数旧版数值自愈保留 | PASS |
| 结果契约 | 写 JSON 结构违规 → `UNKNOWN` + `result_schema_violation` + `reconcile_before_retry`；只读违规 → `ResultSchemaViolation`；中文非 JSON 文本不误报；顶层非 object / 字段类型 / 必填缺失纯函数覆盖 | PASS |
| 重试解释 | `retry_decision` 六条分支：写永不直接重放、只读仅确定失败且 `safe_idempotent` 可重试 | PASS |
| span 留痕 | `ToolCoordinator` 记录 `retry_decision` / `tool_timeout_seconds`，`state.write_results[0].authoritative_status == "UNKNOWN"`，`tool_unknown_total=1` | PASS |

**全量回归**：`1090 passed / 6 skipped / 1 warning / 26.87s / EXIT=0`；
`compileall` 通过；`ruff check --select E9,F63,F7,F82,F811 xiaozhi/ tests/` 通过。

---

## 4. 真机故障注入验收（8092 隔离实例，2026-12-27）

启动方式：`APPROVAL_ENABLED=false TASK_TRACKING_ENABLED=true REQUIRE_STARTED_FOR_WRITES=true
PYTHONPATH=<backend> .venv/bin/python /tmp/b7_fault_app.py`（8082/8083 未占用，隔离实例 8092）。
MySQL / Milvus / Mongo / Ollama / 本地 HIS 均在线，启动日志含
`工具契约校验通过：共 4 个工具，写工具 ['取消预约挂号', '预约挂号']`。
故障注入仅作用于该隔离进程：把真实 `预约挂号` 与 `查询是否有号源` 的 `timeout_seconds`
改为 `0.05s`，Adapter 模拟 `0.5s` 慢上游；脚本化模型稳定触发真实
HTTP → Engine → ToolCoordinator → SecureToolExecutor 全链路。验证脚本 `/tmp/b7_verify.py`，
结果 `/tmp/b7_verify_result.json`。

| 场景 | 验证点 | 结果 |
|---|---|---|
| 配置生效 | `GET /tools` 显示两个注入工具 `timeout_seconds=0.05` | PASS |
| 写工具超时 | trace `1d8f7b1a953f18ccbf1124d19b215c1c`；事件含 `tool_execute → tool_result → text_response`；`tool_result` 预览 `结果核实中，请勿重复提交。`；Response Gate 日志 `reason=unknown_write`；`Δtool_timeout_total=1`、`Δtool_unknown_total=1`、`Δtask_unknown_total=1`；span `retry_decision=reconcile_before_retry`、`tool_timeout_seconds=0.05`、`execution_time_ms=50.0` | PASS |
| 只读工具超时 | trace `bc43481f85d4d3a5d3f5c9b245dcac4d`；`tool_result` 预览 `工具【查询是否有号源】查询超时（0.05s），请稍后重试。`；`Δtool_timeout_total=1`、`Δtool_unknown_total=0`、`Δtask_unknown_total=0`；span `retry_decision=never`、`tool_timeout_seconds=0.05` | PASS |
| 日志坏标记 | `Traceback` / `ERROR` / `GeneratorExit` / `async generator ignored` 均为 0 | PASS |

---

## 5. 语义澄清与已知边界

1. **本地超时 ≠ 远端停止**：`asyncio.wait_for` 只终止本地等待，不取消医院侧可能已受理的请求；
   因此写工具超时必须保持 `UNKNOWN`，由后续对账查明业务事实（方案 §4 规则 8/9）；
2. **`retry_decision` 只解释不执行**：本批不自动重试任何写 Adapter；
   `reconcile_before_retry` 表示「先查业务事实，仍不确定则保持 `UNKNOWN`」；
3. **中文文本结果不判 JSON 契约**：四个真实业务工具返回中文语句，不设 `result_schema` 或
   即便声明也只对合法 JSON 生效，避免误把患者可读消息判为结构违规；
4. **执行后审计失败**：仍走 B3-3 口径 `audit_after_failed` + `state.mark_needs_review`，
   绝不假装副作用回滚；
5. **真机调试记录**：故障注入早期版本因只替换 `container.chat_model` 而
   `ModelRunner` 按调用从 `engine.chat_model` 现取，导致真实 Ollama 参与并产生纠正重试；
   修正后隔离实例全绿。该现象再次印证 B3-4「运行时依赖按调用现取」的协作者约定。

---

## 6. 下一批（B8）入口

* 按方案 Phase 3.3 与批次表 B8（Context trust / summary / token budget）推进；
* 全量回归基线 **1090 passed / 6 skipped**，ruff 窄规则集 + compileall 通过；
* 后续仍按序 B8 → B9 后置，B1–B8 完成后按方案 §6 做阶段性冻结再决定形态 A / C。
