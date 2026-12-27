# 主体 Agent 整改 · B6 交付与验收：ToolDefinition 契约与注册期校验

> **冻结基线**：`60b2c98`（B5 画像可信身份、受控任务与删除 Tombstone，1040 passed / 6 skipped）
> **交付时间**：2026-12-27
> **文档性质**：Phase 3 / 批次 B6 交付物。落地《主体Agent生产化架构最终整改方案》
> Phase 3.1 与批次表 B6 行（ToolDefinition 契约与注册期校验）。

---

## 1. 目标与边界（方案 Phase 3.1 / 批次表 B6）

1. **契约字段真正生效**：`effect` / `risk_level` / `approval_required` /
   `idempotency_required` / `retry_policy` / `timeout_seconds` / `result_schema` /
   `permissions_required` 不允许自相矛盾，也不允许只存在于 DTO 中；
2. **注册期 fail-fast**：非法工具定义不得进入 `ToolRegistry`（此前只在审批开启时
   由组合根做一次体检，默认注册路径仍可能放进非法定义）；
3. **写工具清单派生**：消除 `core/write_tools.WRITE_TOOL_NAMES` 手工名单与
   `ToolDefinition.effect` 的双源漂移风险；启动时从注册表 `effect == "write"`
   派生并做一致性断言，新增写工具若漏声明或漏登记 STARTED/UNKNOWN 保护则拒绝启动；
4. **组合根无条件体检**：无论审批开关与否，工具注册完成后都执行契约守卫；
5. **验收**：34 条 B6 护栏测试、全量回归、双实例真机（审批开 / 审批关）通过。

**明确不做**：`timeout_seconds` 由执行协调层强制执行与结果不确定判定（B7）；
`SecureToolExecutor` 的 UNKNOWN / 写操作故障注入（B7）；`result_schema` 对工具
返回值的运行时结构校验（B7，本批只做 schema 定义合法性校验）；上下文信任与预算（B8）。

---

## 2. 核心变更

### 2.1 `ToolDefinition` 契约强化（`xiaozhi/core/tool.py`）

* 新增 `ToolContractError(ValueError)`，以及闭集常量 `EFFECTS` / `RETRY_POLICIES` /
  `PARAM_TYPES`；
* `__post_init__` 拒绝未知 `risk_level` / `effect` / `retry_policy`；`effect` 留空时
  仍按 `risk_level` 推导（READ_ONLY → `read_only`，WRITE/DESTRUCTIVE → `write`）；
* `validate_contract() -> Optional[str]` 从「只查能否判定」扩展为「字段冲突体检」：

| 类别 | 拒绝条件 |
|---|---|
| 基础 | 名称/描述为空；未知风险级别、副作用类型、重试策略；`timeout_seconds <= 0` 或非数字 |
| 参数 | 参数定义非列表、空名称、重名、非法 JSON Schema 基础类型 |
| 权限/结果 | `permissions_required` 含空/非字符串；`result_schema` 非 dict 或 `type != "object"` |
| 一致性 | `READ_ONLY` 风险声明 `effect="write"`；WRITE/DESTRUCTIVE 风险声明 `effect="read_only"` |
| 写工具 | 未声明 `idempotency_required`；声明 `retry_policy="safe_idempotent"`（结果未知时禁止盲目重试，须 `never` / `query_before_retry`） |
| 只读工具 | 声明 `approval_required` / `idempotency_required` / `retry_policy="query_before_retry"` |

* 明确保留灰度语义：**不强制写工具一律 `approval_required=True`**（审批是否需要由
  审批开关 + 该字段决定），既有只读工具零改动。

### 2.2 注册期 fail-fast（`xiaozhi/tools/registry.py`）

* `ToolRegistry.register(tool, *, strict=True)`：默认调用 `definition.validate_contract()`，
  不合规立即抛 `ToolContractError`，工具不进注册表；`strict=False` 仅供契约体检
  测试构造非法定义后验证 `validate_contracts()`；
* 拒绝同名工具重复注册（避免同一工具名两份定义造成执行契约歧义）；
* `register_all(..., strict=True)` 与 `write_tool_names()`（从 `effect` 派生）。

### 2.3 写工具清单派生与启动期守卫

| 文件 | 变更 |
|---|---|
| `xiaozhi/core/write_tools.py` | 新增 `derive_write_tool_names(definitions)` 与 `assert_write_tool_names(definitions)`；`WRITE_TOOL_NAMES` 保留为启动期一致性断言的期望快照，不再靠人工维护来「顺便」保护新写工具；不一致抛 `ToolContractError`（列出「注册表未声明的既有写工具」与「新增未登记写工具」） |
| `xiaozhi/runtime/write_tools.py` | 兼容转出两个新函数 |
| `xiaozhi/tools/contracts.py`（新建） | `ensure_tool_contracts(registry)`：先 `validate_contracts()`，再 `assert_write_tool_names()`；失败统一抛 `ProductionConfigError`，成功返回派生写工具名集合 |
| `xiaozhi/application.py` | 注册 4 个真实工具后立即调用 `ensure_tool_contracts`（**无论 `approval_enabled` 开或关**），并打印 `工具契约校验通过：共 4 个工具，写工具 ['取消预约挂号', '预约挂号']`；删除原先只在审批开启时执行的重复体检 |
| `xiaozhi/server/routes.py` | `/tools` 运维视图补充 `effect` / `approval_required` / `idempotency_required` / `retry_policy` / `timeout_seconds`，便于核对生效契约（纯增量字段） |

### 2.4 既有测试调整

`tests/security/test_p0_02_acceptance.py::test_unknown_risk_level_is_rejected_at_definition_time`：
新增断言「默认 `registry.register(_BadTool())` 抛 `ToolContractError`」，再用
`strict=False` 注册以继续验证 `validate_contracts()` 能收集被绕过构造的非法定义。

---

## 3. 验收：单测（`tests/unit/test_b6_tool_contract.py`，34 条）

| 组 | 覆盖用例 | 结果 |
|---|---|---|
| 真实工具与派生 | 4 个真实工具契约全合规；`effect` 按 `risk_level` 推导；`registry.write_tool_names()` == `derive_write_tool_names()` == `WRITE_TOOL_NAMES`；`ensure_tool_contracts` 通过 | PASS |
| 构造期 | 未知 `risk_level` / `effect` / `retry_policy` 抛 `ToolContractError` | PASS |
| 契约冲突 | 20 组参数化非法定义（空名/描述、风险与副作用冲突、超时非正、参数重名/空名/非法类型、权限与结果 schema 非法、写缺幂等、写盲目重试、只读要求审批/幂等/query_before_retry） | PASS |
| 合法契约 | 只读、只读 + safe_idempotent、写 + query_before_retry、写 + never 均通过 | PASS |
| 篡改防御 | 构造后篡改 `effect` / `risk_level` / `retry_policy` 仍被 `validate_contract` 报出 | PASS |
| 注册期 | 默认注册非法定义抛 `ToolContractError` 且不入表；`strict=False` 供体检并触发 `ProductionConfigError`；重名注册拒绝；`write_tool_names()` 按 `effect` 派生 | PASS |
| 启动守卫 | 新增未登记写工具 / 漏掉既有写工具时 `assert_write_tool_names` 与 `ensure_tool_contracts` 均 fail-closed | PASS |

**全量回归**：`1074 passed / 6 skipped / 1 warning / 26.44s / EXIT=0`；
`compileall` 通过；`ruff check --select E9,F63,F7,F82,F811 xiaozhi/ tests/` 通过。

---

## 4. 真机验收（双实例，2026-12-27）

启动方式：`python run.py --port 8082`（默认，审批开）与
`APPROVAL_ENABLED=false TASK_TRACKING_ENABLED=true REQUIRE_STARTED_FOR_WRITES=true python run.py --port 8083`；
MySQL / Milvus / Mongo / Ollama 均在线。验证脚本 `/tmp/b6_verify.py`，
结果 `/tmp/b6_verify_result.json`。

| 实例 | 场景 | 结果 |
|---|---|---|
| 8082 / 8083 | 启动日志 | 两实例均打印 `工具契约校验通过：共 4 个工具，写工具 ['取消预约挂号', '预约挂号']`（8083 审批关闭亦执行） |
| 8082 / 8083 | `GET /tools` | 4 个工具；`预约挂号`（`write` / `approval_required=true` / `idempotency_required=true` / `query_before_retry` / `timeout_seconds=30`）、`取消预约挂号`（`destructive` → `effect=write`，其余同上）；`查询是否有号源` 与 `查询科室专家`（`read_only` / `approval_required=false` / `idempotency_required=false` / `never` / `30`） |
| 8083 | `/xiaozhi/chat?format=events` 问候 | 200，3 个事件，trace `eb839770d5dfd91e9f17df2381b6aecc`，问候快路径正常 |
| 8083 | 真实工具调用「查询呼吸内科还有号源吗」 | 200，事件序列含 `agent_start → turn_start → text_response → tool_execute → tool_result → turn_end → … → agent_end`，trace `27c64a273393512908a4d4cded4e9da9`，契约强化未破坏执行链路 |
| 8082 / 8083 | 启动与请求日志坏标记 | `Traceback` / `ERROR` / `GeneratorExit` / `async generator ignored` 均为 0 |

---

## 5. 语义澄清与已知边界

1. **`effect` 是唯一写操作判据**：`ToolDefinition.is_write` 与从注册表派生的写工具名
   均取自 `effect`；`WRITE_TOOL_NAMES` 退化为启动期一致性断言的期望快照，防止新增
   写工具绕过 STARTED / UNKNOWN 保护；
2. **新增写工具的正确姿势**：定义 `effect="write"`（或与 `risk_level` 一致的推导）、
   `idempotency_required=True`、`retry_policy in ("never", "query_before_retry")`，
   并同步 `WRITE_TOOL_NAMES`；漏任一项在启动期即拒绝，不会静默带病上线；
3. **审批字段灰度语义**：写工具不强制 `approval_required=True`，审批是否需要仍由
   审批开关与该字段共同决定；但只读工具声明 `approval_required=True` 视为契约冲突；
4. **执行层校验边界（B7）**：`timeout_seconds` 的强制执行、`result_schema` 对返回值的
   结构校验、`retry_policy` 的运行时解释与写操作 UNKNOWN 判定属 B7；
   B6 只保证「契约定义合法、注册期强校验、启动期清单一致」；
5. **`strict=False` 仅用于测试**：生产代码一律使用默认严格注册，不要为绕过体检传该参数。

---

## 6. 下一批（B7）入口

* 按方案 Phase 3.2 与批次表 B7（SecureToolExecutor / Timeout / UNKNOWN）：
  把 `timeout_seconds` 落到工具执行协调层、区分「执行前超时」与「结果不确定」、
  按 `retry_policy` 统一解释重试、按 `result_schema` 校验返回结构，并完成写操作
  故障注入验收；
* 全量回归基线 **1074 passed / 6 skipped**，ruff 窄规则集 + compileall 通过；
* 后续仍按序 B7 → B8（Context trust / summary / token budget）→ B9 后置，
  B1–B8 完成后按方案 §6 做阶段性冻结再决定形态 A / C。
