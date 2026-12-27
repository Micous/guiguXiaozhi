# 主体 Agent 整改 · B3-3 交付与验收：取消 / 故障终态语义与 UNKNOWN 收窄

> **冻结基线**：`f20ee9f`（修复硬编码过期日期单测，938 passed / 6 skipped / EXIT=0）
> **交付时间**：2026-12-27
> **文档性质**：Phase 3 / 批次 B3-3 交付物。落地《主体Agent生产化架构最终整改方案》
> §4 规则 9（执行后审计失败不得假装回滚）与《B3-调研与分批实施方案》§3.3 终态语义；
> 同时收窄 B3-2 遗留的「只读工具 phantom UNKNOWN」噪音。

---

## 1. 目标与边界（方案 §3.3）

1. `run()` 生命周期壳的 `finally` **幂等**持久化 `task_tracker.finish()`：正常路径
   `_finalize` 已写则 no-op；取消 / 断开 / 未处理异常路径补齐任务终态；
2. **不补发 `AgentEndEvent`**（`finally` 里绝不 yield，B1 纠偏结论）；
3. Run outcome 指标明确化：`run_completed_total` / `run_timeout_total`；
4. 终态语义：`FAILED → NEEDS_REVIEW → UNKNOWN → WAITING_APPROVAL → SUCCEEDED`；
5. 取消 / 超时 / 结果未知：**写工具**落 `UNKNOWN` 待对账，只读工具不制造 phantom UNKNOWN；
6. 执行后审计失败（规则 9）→ 任务 `NEEDS_REVIEW`，不伪装回滚；
7. `recover_stale()` 收窄：写工具 `STARTED` → `UNKNOWN`，只读 → `INTERRUPTED`
   （InMemory 与 MySQL 口径一致）；
8. 并发隔离：`AgentEngine` 进程级单例的 `TaskTracker` 改为每次 Run 派生独立绑定。

**明确不做**：`RunFinalizer` 结构抽取（B3-4）；`ToolDefinition.effect` 声明式门控（B6）；
真实写工具端到端取消演练需完整审批 UI（写工具取消由故障注入单测覆盖）。

---

## 2. 核心变更

### 2.1 生命周期壳：`run()` finally 幂等终态化（`runtime/engine.py`）

```python
run_tracker = template.for_run() if callable(getattr(template, "for_run", None)) else template
...
finally:
    if outcome == "unknown":
        outcome = "generator_closed"
    if run_tracker and run_tracker.task_id:
        if not run_tracker.finished:
            fallback_status = (
                "NEEDS_REVIEW" if run_tracker.needs_review
                else "UNKNOWN" if run_tracker.has_unknown_write
                else "CANCELLED" if outcome in ("cancelled", "generator_closed")
                else "FAILED" if outcome == "error"
                else "SUCCEEDED" if outcome == "completed"
                else "CANCELLED"
            )
            await run_sync_io_protected(run_tracker.finish, fallback_status)
        final_status = run_tracker.final_status or fallback_status
        # task_needs_review_total / task_unknown_total
    if outcome == "completed": run_completed_total += 1
    if budget.time_exceeded:   run_timeout_total += 1
```

* 正常路径 `_finalize` 已 `finish()` → `finished=True` → finally 为 no-op（不会重复写 `task_finished` 事件）；
* 取消（`CancelledError`）/ 客户端断开（`GeneratorExit`）/ 未处理异常：只持久化终态 + 指标，
  **不 yield、不补发 `AgentEndEvent`**；
* 短路分支（问候 / 医疗安全 / 科室守卫）在 `task_tracker.begin()` 之前返回，`task_id` 为空 → 不收尾。

### 2.2 任务终态优先级（`_finalize`，`runtime/engine_phases.py`）

| 优先级 | 条件 | 终态 |
|---|---|---|
| 1 | `result.error`（模型/未处理异常） | `FAILED` |
| 2 | `state.needs_review`（执行后审计失败等） | `NEEDS_REVIEW` |
| 3 | `state.has_unknown_write`（写工具 `authoritative_status=UNKNOWN`） | `UNKNOWN` |
| 4 | `state.approval_required`（审批短路） | `WAITING_APPROVAL` |
| 5 | 其余正常完成 | `SUCCEEDED` |

取消 / 断开路径由 `run()` finally 收口为 `CANCELLED`（除非写工具结果未知 → `UNKNOWN`、
待核查 → `NEEDS_REVIEW`）。

### 2.3 `TaskTracker`（`runtime/task_tracker.py`）

* `for_run()`：每次 Run 派生独立绑定（共享 repo 与 model_id）；模板仅在 `begin()` 时
  回写 `task_id/execution_id` 以兼容旧测试观察方式，运行期读写全在子实例，消除并发串扰；
* `finish()` **幂等**：首次状态锁定（`lock_status` / `_final_status`），重复调用 no-op；
  首次落库失败保留状态，finally 重试同一状态（`WAITING_APPROVAL` 不会被 `SUCCEEDED` 覆盖）；
* 同步置位 API：`flag_unknown_write()` / `flag_needs_review(reason)` / `lock_status(status)` ——
  取消收尾的落库在后台线程完成，engine finally 立刻读取标志，不依赖线程调度时机；
* `tool_finished(..., authoritative_status="UNKNOWN")`：写工具记 `UNKNOWN` 而非 `FAILED`，
  并置 `_unknown_write`；
* `tool_unknown(exec_id, tool_name, reason=...)`：取消/结果不确定 → `UNKNOWN` 待对账 + 事件 `tool_unknown`；
* `mark_needs_review(reason)`：任务待核查 + 事件 `needs_review`；
* `mark_unknown_write(reason)`：拿不到 `tool_execution_id`（取消在 STARTED 落库 await 上）时的
  任务级兜底 + 事件 `write_unknown`。

### 2.4 取消收口：覆盖「STARTED 落库 → 执行 → 终态落库」整段

新增 `runtime/tool_cancellation.py::settle_cancelled_tool`（`ToolCoordinator` 与审批兜底共用）：

| 取消时点 | 写工具 | 只读工具 |
|---|---|---|
| `try_tool_started` 的 await（无 exec_id） | 任务级 `UNKNOWN`（`mark_unknown_write`），悬挂 STARTED 由恢复扫描收敛 | 无 phantom UNKNOWN，悬挂 STARTED 由恢复扫描标 `INTERRUPTED` |
| `secure_executor.execute` 期间（有 exec_id、结果未知） | 记录 `UNKNOWN` + `tool_unknown_total` | 记录 `FAILED` |
| 执行已返回、终态落库 await 期间（结果已知） | 按真实结果落终态（`SUCCEEDED/FAILED/UNKNOWN`，含 `authoritative_status` 与 `needs_review`） | 按真实结果落终态 |

`ToolCoordinator` 调整：`try_tool_started` 先于 `yield ToolExecuteEvent`（外部事件序列不变），
客户端收到 `tool_execute` 即断开时记录已存在且 `tool_execution_id` 已知，收口可精确落库。

### 2.5 执行后审计失败（规则 9）

`SecureToolExecutor._audit_after_execution` 改为返回 `bool`；失败时：

* `audit_after_failed_total += 1`；
* `ToolResult.metadata["audit_after_failed"] = True`（结果本身不伪装失败/回滚）；
* `ToolCoordinator` / 审批兜底：`state.mark_needs_review("audit_after_failed")` +
  `tracker.mark_needs_review` + span `needs_review=True` + WARNING；
* `_finalize` 任务终态 `NEEDS_REVIEW`，`run()` finally 计 `task_needs_review_total`。

### 2.6 `recover_stale()` 收窄（`repositories/task_repo.py`）

* 写工具（`WRITE_TOOL_NAMES`）的 `STARTED` → `UNKNOWN`，计入 `unknown_tool_executions`；
* 只读工具的 `STARTED` → `INTERRUPTED`，计入新增 `interrupted_tool_executions`；
* 两者都写 `ended_at`；MySQL 版查询补 `tool_name` 列，与 InMemory 口径一致；
* `RecoveryReport.to_dict()` 增加 `interrupted_tool_executions`；启动日志同步打印三类计数。

写工具清单下沉至 `xiaozhi/core/write_tools.py`（单一事实来源），`runtime/write_tools.py`
保留兼容转出，避免 `repositories → runtime` 反向依赖。

### 2.7 取消免疫收尾写入（`ops/bounded_io.py`）

```python
async def run_sync_io_protected(fn, /, *args, **kwargs) -> Tuple[bool, Optional[T]]:
    task = asyncio.ensure_future(run_sync_io(fn, *args, **kwargs))
    ...
    try:
        return True, await asyncio.shield(task)
    except asyncio.CancelledError:
        return False, None  # 后台任务继续跑完
```

**真机暴露的问题**：在 Starlette/anyio 的取消作用域里直接 `await run_sync_io(...)` 会被
**二次取消**——排队中的工作项甚至还没进线程池就被取消，导致任务终态停在 `RUNNING`、
工具终态停在 `STARTED`。收尾落库（`finish` / `tool_finished` / `tool_unknown` /
`mark_needs_review` / `mark_unknown_write`）全部改走 `run_sync_io_protected`，
调用方被取消时只放弃等待，后台线程继续把终态写进库；同时任务级标志在调度前同步置位。

### 2.8 新增指标（`ops/metrics.py`）

| 指标 | 含义 |
|---|---|
| `run_completed_total` | 正常完成（outcome=completed）的 Run 数 |
| `run_timeout_total` | 收尾时已超出请求时间预算的 Run 数 |
| `task_unknown_total` | 任务终态 `UNKNOWN`（写工具结果未核实） |
| `task_needs_review_total` | 任务终态 `NEEDS_REVIEW`（执行后审计失败等） |
| `tool_unknown_total` | 工具结果不确定（返回 `authoritative_status=UNKNOWN` 或写工具执行中被取消） |
| `audit_after_failed_total` | 工具已执行但执行后审计写入失败（须对账） |

---

## 3. 验收：单测（`tests/unit/test_b3_3_terminal_state.py`，27 条）

| 组 | 覆盖点 | 结果 |
|---|---|---|
| 取消免疫写入 | `run_sync_io_protected` 正常完成 / 调用方取消后后台仍写完成 | PASS |
| TaskTracker | `for_run()` 并发隔离；`finish()` 幂等与首次状态锁定；首次落库失败后同状态重试；`authoritative_status=UNKNOWN` 置 `has_unknown_write`；`tool_unknown`；`mark_needs_review` | PASS |
| 恢复扫描 | InMemory 写→`UNKNOWN` / 只读→`INTERRUPTED` + `ended_at`；MySQL 口径一致（SELECT 含 `tool_name`、UPDATE 写 `ended_at`） | PASS |
| 工具层取消 | 写工具 execute 被取消 → `UNKNOWN` + `tool_unknown_total`；只读 → `FAILED` 无 phantom；取消在 `try_tool_started` await → 写任务级 `UNKNOWN`（`write_unknown` 事件）、只读无噪音；取消在终态落库 await → 按真实结果补落（`SUCCEEDED`/`UNKNOWN`），绝不留 `STARTED` | PASS |
| 结果未知 / 审计失败 | `authoritative_status=UNKNOWN` → 工具与 state 双 UNKNOWN；`audit_after_failed` → `NEEDS_REVIEW`、结果仍成功返回、副作用 `committed=True`；`SecureToolExecutor` 审计失败置 metadata + `audit_after_failed_total` | PASS |
| 引擎终态 | 正常完成 `SUCCEEDED` 且 `task_finished` 仅 1 条（finally 幂等）；`CancelledError` → `CANCELLED` 且无 `AgentEndEvent`；`aclose`/`GeneratorExit` → `CANCELLED`；未处理异常 → `FAILED`；模型错误 → `FAILED`；写工具 UNKNOWN → 任务 `UNKNOWN`；审计失败 → 任务 `NEEDS_REVIEW`；审批短路 → `WAITING_APPROVAL` 不被覆盖；超时 → `run_timeout_total`；并发两请求任务绑定隔离 | PASS |

```text
27 passed（新）→ 全量 965 passed / 6 skipped / 1 warning / 26.27s / EXIT=0
ruff check --select E9,F63,F7,F82,F811：All checks passed!
compileall：通过
```

既有护栏零删改：`test_run_context.py`（B1 13 条）、`test_task_start_guarantee.py`（B3-2 11 条）、
`test_tool_coordinator.py`、`test_phase5_storage_and_task.py`、`test_approval_auto_execution.py` 全绿。

---

## 4. 真机验收（双实例，2026-12-27）

脚本：`/tmp/b3_3_verify.py`；原始输出：`/tmp/b3_3_verify_result.json`、`/tmp/b3_3_verify_output.log`、
`/tmp/b3_3_8082.log`、`/tmp/b3_3_8083.log`。

### PART A｜8082（默认 `TASK_TRACKING_ENABLED=false`）

| 项 | 内容 | 结果 |
|---|---|---|
| A1 | 启动正常（含「写操作当前无 STARTED 保障」WARNING），无启动失败 | PASS |
| A2 | 真实对话（查询号源）返回 200、`/trace/{id}` 200（2996 字节） | PASS |
| A3 | 指标：`run_completed_total=1`、`run_finished_total=1`、`run_unhandled_error_total=0`；新任务指标全 0（灰度关闭零副作用） | PASS |
| A4 | 日志无 `Traceback` / `GeneratorExit` / `async generator ignored` / `ERROR` | PASS |

### PART B｜8083（`TASK_TRACKING_ENABLED=true` + `REQUIRE_STARTED_FOR_WRITES=true`）

| 项 | 内容 | 结果 |
|---|---|---|
| B1 | 启动日志「任务生命周期持久化已启用」，无「无 STARTED 保障」WARNING | PASS |
| B2 | 正常对话 MySQL 落库：`agent_tasks.status=SUCCEEDED`、`agent_executions.status=SUCCEEDED` 且 `ended_at` 非空；工具 `STARTED→SUCCEEDED`、`side_effect_committed=0`、`ended_at` 非空；`task_events` 恰为 `task_started, tool_finished, task_finished`（`task_finished` 仅 1 条 → finally 幂等） | PASS |
| B3 | 指标：`run_completed_total=1`、`run_finished_total=1`、`tool_unknown_total=0`、`task_unknown_total=0`、`task_needs_review_total=0`、`audit_after_failed_total=0` | PASS |
| B4 | 客户端中途断开（`format=events` 读到 `text_response`/`tool_execute` 即关闭）：任务 `CANCELLED`、执行 `CANCELLED`、`task_finished` 载荷 `{"status":"CANCELLED"}`；无 `AgentEndEvent` 补发 | PASS |
| B5 | 取消定向复测（收到 `tool_execute` 即断开，连续 6 次）：6/6 任务 `CANCELLED`、只读工具记录 `FAILED`（非 `STARTED`）、无 `RUNNING` 悬挂 | PASS |
| B6 | 日志无 `Traceback` / `GeneratorExit` / `async generator ignored` / `RuntimeError` / `ERROR` | PASS |

> **真机暴露并已修复的两个缺口（B3-3 范围内）**
> 1. 取消落在「工具已返回 → `tool_finished` 落库 await」之间时，只读工具记录曾停留在
>    `STARTED`。→ 取消保护区扩大到 `try_tool_started → 执行 → 终态落库` 整段，
>    共用 `settle_cancelled_tool` 收口；`try_tool_started` 提前到 `tool_execute` 事件之前。
> 2. anyio 取消作用域会对收尾 await 二次取消，导致排队中的写入被取消：任务停在
>    `RUNNING`、工具停在 `STARTED`（间歇复现 2/6）。→ 收尾落库全部改走
>    `run_sync_io_protected`（shield + 后台完成），任务级标志同步置位、终态同步锁定。
>    修复后连续 6 次取消全部收敛为 `CANCELLED` + 工具 `FAILED`。

---

## 5. 语义澄清与已知边界

1. **取消 ≠ 远端写已取消**：`CANCELLED` 只表示调用方不再等待；写工具一旦进入执行，
   结果未知时记录 `UNKNOWN`、任务 `UNKNOWN`，必须查业务事实对账，绝不自动重试；
2. **结果已知的收尾取消**：按真实结果落终态（写工具成功即 `side_effect_committed=1`），
   不制造 phantom `UNKNOWN`；
3. **拿不到 `tool_execution_id` 的写工具取消**（取消恰在 STARTED 落库 await 上）：
   任务级 `UNKNOWN`（`write_unknown` 事件），悬挂的 `STARTED` 由重启后的
   `recover_stale()` 标 `UNKNOWN` 收敛；这是当前残余窗口，影响仅限「重启前该条记录
   仍是 STARTED」，任务终态与指标已正确；
4. `run_timeout_total` 为收尾时点预算已超时的 Run 数（与 `_degrade_on_time_budget` 降级路径并行统计）；
5. `NEEDS_REVIEW` / `UNKNOWN` 为新增任务状态值，MySQL `agent_tasks.status` 为 `VARCHAR(32)`，
   无需迁移。

## 6. 下一批（B3-4）入口

* 抽取 `RunFinalizer`：把 `_finalize_response_gate` / `_persist_and_extract` / `_finalize`
  平移到协作者，接口 `finalize(outcome, ...)` 一次到位；`EnginePhases` 保留委托壳；
* 复用 B2 逐字等价证明（事件序列、metadata、messages、state、文本账本全一致）；
* 全量回归 + 8082/8083 真机复验 + 单独提交推送。
