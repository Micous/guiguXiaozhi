# 主体 Agent 整改 · B3-4 交付与验收：抽取 `RunFinalizer`（收尾三阶段协作者）

> **冻结基线**：`fa6ee0f`（B3-3 取消/故障终态语义与 UNKNOWN 收窄，965 passed / 6 skipped）
> **交付时间**：2026-12-27
> **文档性质**：Phase 3 / 批次 B3-4 交付物。落地《B3-调研与分批实施方案》§3 B3-4 行与
> §4 D3：终态语义在 B3-3 定死之后，把 `_finalize_response_gate` /
> `_persist_and_extract` / `_finalize` 平移到协作者，`finalize(outcome, ...)`
> 以权威 outcome 为入口，`EnginePhases` 保留委托壳。

---

## 1. 目标与边界（方案 §3 B3-4 / §4 D3）

1. 新建 `runtime/run_finalizer.py::RunFinalizer`，承接一次 Run 的收尾三阶段：
   * `finalize_response_gate`：写操作收尾的确定性门控（Phase 4 / P0-05）；
   * `persist_and_extract`：会话落库（失败不阻断）+ 患者画像抽取钩子；
   * `finalize(outcome, ...)`：指标收口 + 任务终态化（B3-3 语义）+ `AgentEndEvent`；
2. 方法体自 `engine_phases.py` **逐字平移**，仅 `self.xxx` → 显式参数；
3. 与 B2 协作者（`ModelRunner` / `LoopController` / `ToolCoordinator`）同一风格：
   协作者实例**不持有任何请求级状态**，`metrics` / `persister` / `conversation_store` /
   `profile_service` / `task_tracker` 由委托壳按每次调用传入，构造后替换引擎依赖仍生效；
4. `EnginePhases` 保留三个同名委托壳，`_run_body` 与三个短路分支调用点零改动；
5. **行为不变**：事件序列 / metadata / messages / state / result / metrics / MySQL 落库全一致。

**明确不做**：终态语义调整（B3-3 已定死）；`_short_circuit_*` 三个短路收尾迁移；
审批兜底 `_execute_approved_operation` 迁移；`EnginePhases` mixin 删除；
B4（Context trust / Memory ID）、B6（`ToolDefinition.effect`）等后续批次。

---

## 2. 核心变更

### 2.1 `RunFinalizer` 协作者（`runtime/run_finalizer.py`，新建）

* `RunFinalizer()` 无构造参数、无实例属性（`vars(engine._run_finalizer) == {}`），
  可被并发请求共享同一实例；
* 三个公开异步生成器方法：

| 方法 | 迁自 | 运行时依赖（按调用传入） |
|---|---|---|
| `finalize_response_gate(*, state, result, trace_id, metrics)` | `EnginePhases._finalize_response_gate` | `metrics` |
| `persist_and_extract(*, memory_id, history, user_input, state, result, trace_id, persister, conversation_store, profile_service)` | `EnginePhases._persist_and_extract` | `persister` / `conversation_store` / `profile_service` |
| `finalize(outcome, *, result, state, turns, trace_id, started, metrics, task_tracker)` | `EnginePhases._finalize` | `metrics` / `task_tracker` |

* `finalize(outcome, ...)` 第一个参数为 Run 级权威 outcome（`completed` / `cancelled` /
  `error` / `generator_closed`），由调用方显式传入，不再全部靠 `result.error` 反推；
* 终态映射抽成纯函数 `terminal_status(outcome, *, result, state)`：
  * `outcome == "completed"`：逐字保留 B3-3 优先级
    `FAILED → NEEDS_REVIEW → UNKNOWN → WAITING_APPROVAL → SUCCEEDED`；
  * 非 `completed`：与 `AgentEngine.run()` 的 `finally` 兜底同口径
    `NEEDS_REVIEW → UNKNOWN → CANCELLED → FAILED → SUCCEEDED`（取消 ≠ 写已取消）；
* 任务终态落库仍走 `lock_status`（同步锁定首次状态）+ `run_sync_io_protected(tracker.finish, status)`
  （取消免疫），`done=False` 时 `raise asyncio.CancelledError`（B3-3 语义不变）。

### 2.2 `EnginePhases` 委托壳（`runtime/engine_phases.py`）

```python
async def _finalize_response_gate(self, state, result, trace_id):
    async for _ev in self._run_finalizer.finalize_response_gate(
        state=state, result=result, trace_id=trace_id, metrics=self.metrics
    ):
        yield _ev

async def _persist_and_extract(self, *, memory_id, history, user_input, state, result, trace_id):
    async for _ev in self._run_finalizer.persist_and_extract(
        ..., persister=self.persister,
        conversation_store=self.conversation_store,
        profile_service=self.profile_service,
    ):
        yield _ev

async def _finalize(self, *, result, state, turns, trace_id, started):
    async for _ev in self._run_finalizer.finalize(
        "completed", result=result, state=state, turns=turns,
        trace_id=trace_id, started=started,
        metrics=self.metrics, task_tracker=self.task_tracker,
    ):
        yield _ev
```

* `engine.py` 的 `_run_body` 第 4.5 / 5 / 6 步与三个短路分支调用点**零改动**；
* 当前 4 处调用点都处于「正常完成 / 短路完成」路径，委托壳显式传 `outcome="completed"`；
  取消 / 异常 / 客户端断开由 `AgentEngine.run()` 的 `finally` 兜底（B3-3），不经过 `finalize`；
* 清理 `engine_phases.py` 中随方法体迁出的导入（`AgentEndEvent`、`run_sync_io_protected`、
  `curate_final_reply`）；`engine.py` 两处历史 F401 按方案 §5 第 5 条不顺手处理。

### 2.3 装配（`runtime/engine.py`）

```python
# B3-4：收尾三阶段迁到 RunFinalizer。实例不持有任何请求级状态；
# 运行时依赖由委托壳按每次调用传入，不在构造期快照。
self._run_finalizer = RunFinalizer()
```

`AgentEngine` 构造后替换 `metrics` / `conversation_store` / `profile_service` /
`task_tracker` / `persister` 的既有装配与单测方式继续生效（有专门护栏钉住）。

### 2.4 为什么三阶段不合并成一个聚合 `finalize` 调用

方案原文写「接口 `finalize(outcome, ...)` 一次到位」，落地为**收尾三阶段同属一个协作者，
终态入口 `finalize(outcome, ...)` 以权威 outcome 为首参**，而不是把门控 + 落库 + 终态
塞进一次调用。原因（均为「行为不变」的硬约束）：

1. `_persist_and_extract` 在 `with trace_span("http.request")` 块内执行，`_finalize` 在块外；
   合并会让 `http.request` span 覆盖 `AgentEndEvent` 与终态落库，改变 trace 结构；
2. `_run_body` 在落库之后、终态之前设置 `span.set_attribute("turns" / "degraded")`；
3. 三个短路分支只做「落库 + 终态」，不经过 Response Gate（`write_operation=False` 时门控本身
   no-op，但调用序列与事件流必须逐字不变）；
4. 事件是实时 `yield` 给客户端流的，聚合会延迟 `TextResponseEvent` / `DegradedEvent` 下发。

---

## 3. 验收：单测（`tests/unit/test_run_finalizer.py`，26 条）

| 组 | 覆盖点 | 结果 |
|---|---|---|
| 装配契约 | `RunFinalizer` 实例无任何请求级/运行时属性；构造后替换 `metrics` / `conversation_store` / `profile_service` 生效，旧 metrics 零副作用 | PASS |
| 逐字等价 | 门控：事件类型、metadata、`result.text`、`state.final_reply_text` 一致；落库：事件、store 落库消息摘要、画像抽取参数一致；终态：`AgentEndEvent` metadata（`turns` / `tool_calls` / `text_length` / `degraded` / `corrective_retries` / `approval_auto_executed`）、MySQL 任务/执行终态、metrics 直方图一致 | PASS |
| 门控语义 | 非写操作 / 审批短路不触发；文本已是裁决结果（UNKNOWN 固定文案）不重复下发 | PASS |
| 落库语义 | 落库失败 → `DegradedEvent(component=memory)` + `result.degraded=True`，不触发画像抽取；成功 → 落库后 fire-and-forget 抽取，参数与落库消息一致 | PASS |
| 终态映射 | `completed` 优先级逐条（SUCCEEDED / FAILED / NEEDS_REVIEW / UNKNOWN / WAITING_APPROVAL）；非 `completed` 与 `run()` finally 同口径（cancelled / generator_closed / error 及叠加 UNKNOWN / NEEDS_REVIEW）；经真实 `TaskTracker` + `InMemoryTaskRepository` 验证任务/执行终态与 `task_finished` 仅 1 条 | PASS |
| 终态落库边界 | `state.task_id` 为空不写终态仍发 `AgentEndEvent`；`state.task_tracker` 为空但 `state.task_id` 存在时回退到传入 `task_tracker`；`run_sync_io_protected` 未完成 → 先同步锁状态、不补写、`CancelledError` 原样抛出 | PASS |
| 引擎接线 | `run()` 正常路径与问候短路路径均经 `RunFinalizer.finalize("completed", ...)` 收口；事件序列 `agent_start → [turn_start] → text_response → agent_end`、落库消息数与指标不变 | PASS |

```text
26 passed（新）→ 全量 991 passed / 6 skipped / 1 warning / 25.61s / EXIT=0
ruff check --select E9,F63,F7,F82,F811：All checks passed!
compileall：通过
```

既有护栏零删改：`test_b3_3_terminal_state.py`（27 条）、`test_run_context.py`（B1 13 条）、
`test_task_start_guarantee.py`（B3-2 11 条）、`test_tool_coordinator.py`、
`test_loop_controller.py`、`test_model_runner.py`、`test_response_gate.py`、
`test_greeting_fast_path.py`、`test_phase5_storage_and_task.py` 全绿。

---

## 4. 真机验收（双实例，2026-12-27）

脚本：`/tmp/b3_4_verify.py`；原始输出：`/tmp/b3_4_verify_result.json`、
`/tmp/b3_4_verify_output.log`、`/tmp/b3_4_8082.log`、`/tmp/b3_4_8083.log`。

### PART A｜8082（默认 `TASK_TRACKING_ENABLED=false`）

| 项 | 内容 | 结果 |
|---|---|---|
| A1 | 启动正常（含「写操作当前无 STARTED 保障」WARNING 1 条），无启动失败 | PASS |
| A2 | 真实对话（查询号源）返回 200、`/trace/{id}` 200（2994 字节） | PASS |
| A3 | 指标：`run_completed_total=1`、`run_finished_total=1`，取消/异常/任务类指标全 0 | PASS |
| A4 | 问候短路（`你好`）：返回 `GREETING_REPLY` 原文、trace 200、`greeting_fast_path_total` +1、`run_completed_total` +1、无任务指标副作用 | PASS |
| A5 | 日志无 `Traceback` / `GeneratorExit` / `async generator ignored` / `RuntimeError` / `ERROR` | PASS |

### PART B｜8083（`TASK_TRACKING_ENABLED=true` + `REQUIRE_STARTED_FOR_WRITES=true`）

| 项 | 内容 | 结果 |
|---|---|---|
| B1 | 启动日志「任务生命周期持久化已启用」，无「无 STARTED 保障」WARNING | PASS |
| B2 | 正常对话 MySQL 落库：`agent_tasks.status=SUCCEEDED`、`agent_executions.status=SUCCEEDED` 且 `ended_at` 非空；工具 `STARTED→SUCCEEDED`、`side_effect_committed=0`、`ended_at` 非空；`task_events` 恰为 `task_started, tool_finished, task_finished`（`task_finished` 仅 1 条） | PASS |
| B3 | 指标：`run_completed_total=1`、`run_finished_total=1`，任务/工具/审计类指标全 0 | PASS |
| B4 | 客户端中途断开（`format=events` 读到 `text_response` 即关闭）：任务 `CANCELLED`、执行 `CANCELLED` 且 `ended_at` 非空、`task_finished` 载荷 `{"status":"CANCELLED"}`、无 `AgentEndEvent` 补发 | PASS |
| B5 | 取消定向复测（收到 `tool_execute` 即断开，连续 6 次）：6/6 任务 `CANCELLED`、只读工具记录 `FAILED` 且 `ended_at` 非空、无 `RUNNING` / `STARTED` 悬挂 | PASS |
| B6 | 日志无 `Traceback` / `GeneratorExit` / `async generator ignored` / `RuntimeError` / `ERROR` | PASS |

> 真机口径与 B3-3 完全一致：本批只平移收尾三阶段，未改终态语义与取消收口路径，
> B3-3 的真机结论（含「anyio 二次取消」修复）原样成立。

---

## 5. 语义澄清与已知边界

1. **`outcome` 是 Run 级事实**：`finalize(outcome, ...)` 的 `outcome` 表示本次 Run 的生命周期
   结局（`completed` / `cancelled` / `error` / `generator_closed`），不是任务终态；
   任务终态由 `terminal_status()` 结合 `result.error` / `state.needs_review` /
   `state.has_unknown_write` / `state.approval_required` 收敛；
2. **当前 4 处调用点都传 `completed`**：正常路径与三个短路分支都是「Run 正常走完」；
   取消 / 未处理异常 / 客户端断开不会走到 `finalize`，由 `run()` 的 `finally` 幂等收口
   （`finally` 里绝不 yield，不补发 `AgentEndEvent`，B1 纠偏结论不变）；
3. **`EnginePhases` mixin 未删除**：B2 交付文档曾注记「mixin 删除随 B3-4 一并处理」，
   本批实际交付以《B3-调研与分批实施方案》§3 B3-4 行为准——只平移收尾三阶段并保留委托壳；
   mixin 仍承载上下文组装、模型/循环/工具委托壳、三个短路分支与审批兜底执行，
   后续如需删除 mixin 应另立批次并逐项确认调用点；
4. **B3-3 残余窗口不变**：取消恰落在 `try_tool_started` 的 await 上时拿不到
   `tool_execution_id`，写工具记任务级 `UNKNOWN`（`write_unknown` 事件），悬挂 `STARTED`
   由重启后的 `recover_stale()` 收敛；
5. **`persist_and_extract` 的画像抽取仍是 fire-and-forget**（`create_task`），
   抽取失败只记日志、不影响响应；B5 会处理画像可信 key 问题，不在本批。

---

## 6. 下一批（B4）入口

* 按《B3-调研与分批实施方案》§3 批次表推进 **B4**（Message ID、Turn ID、revision / CAS
  —— Memory 身份与并发一致性）：复用 B2/B3 的逐字等价 + 真机双实例验收方法；
* 全量回归基线 **991 passed / 6 skipped**，ruff 窄规则集 + compileall 通过；
* 后续仍按序 B5（画像可信 key）→ B6（`ToolDefinition.effect` 契约）→ B7 → B8（摘要角色降级）
  → B9 后置，B1–B8 完成后按方案 §6 做阶段性冻结再决定形态 A / C。
