# 主体 Agent 整改 · B4 交付与验收：Message ID / Turn ID / revision-CAS 与 Memory 并发一致性

> **冻结基线**：`a0a1122`（B3-4 抽取 `RunFinalizer`，991 passed / 6 skipped）
> **交付时间**：2026-12-27
> **文档性质**：Phase 2 / 批次 B4 交付物。落地《主体Agent生产化架构最终整改方案》
> Phase 2.1 / 2.2 / 2.4 与批次表 B4 行（Message ID、Turn ID、revision / CAS ——
> Memory 身份与并发一致性）。

---

## 1. 目标与边界（方案 Phase 2 / 批次表 B4）

1. **消息身份与内容解耦**：消息带不可变 `message_id`、`run_id`、`turn_id`、
   会话内单调 `sequence`；去重**只按 `message_id`**，禁止按文本内容 / 角色 /
   时间窗口推断消息相同；
2. **Turn 身份贯穿**：每次 Run 生成新的 `turn_id`（`RunContext.create`），
   贯穿 `TurnState` → `Persister` 落库消息 → 存储；同一 Turn 的 `message_id`
   是确定性派生（重放/重试幂等），不同 Turn 即使内容完全相同身份也不同；
3. **revision / CAS**：读取返回明确 `revision`；写入在 CAS 成功后
   `revision + 1`；冲突时重读最新版本、按 `message_id` 合并后重试；重试耗尽
   strict 抛 `ConcurrentWriteConflict`、非 strict 返回 `SaveResult(persisted=False)`；
4. **保存结果可确认**：`save` 返回 `SaveResult`（本次消息是否已持久化）；
   「模型已回答但记忆未保存」按 memory 降级事件暴露，**不是**业务写操作结果未知
   （不折算成任务 UNKNOWN）；
5. **MemoryService**：负责 Turn 顺序、消息身份与存储协调；读历史返回 revision
   并识别未完成 Turn（不删改历史、不伪造回复）；
6. **验收**：连续两条内容相同的用户消息都保存；同一请求重放不重复写；不同请求
   内容相同不合并；两实例并发写同一会话无丢失 / 无乱序 / 无 tool call 错配；
   user 落库后、assistant 落库前崩溃可识别未完成 Turn。

**明确不做**：画像抽取任务管理、可信 profile key、删除 tombstone（B5）；
`ToolDefinition.effect` 契约（B6）；摘要角色降级 / token 预算（B8）；
会话存储物理分表 / 迁移脚本（Mongo 文档内 `version` 字段沿用，无 DDL 变更）。

---

## 2. 核心变更

### 2.1 消息身份（`core/message.py`）

* `Message` 新增三个可选字段：`run_id`、`turn_id`、`sequence`（`timestamp` 即
  `created_at`；`tool_call_id` 已有）；
* `to_dict` / `from_dict` / `from_dict_safe` 全量往返；旧文档缺三字段 → `None`；
  脏 `sequence`（非整数 / bool）容错为 `None`，绝不让整条消息加载失败。

### 2.2 存储层（`memory/store.py`）

* **去重语义修正**：删除 `_message_signature`（内容签名），`_merge_messages`
  改为**只按 `message_id` 判等**（theirs 为基底、ours 中未见消息追加；空
  `message_id` 视为互不相同保守追加）；
* **revision / CAS 上收基类**：
  * `ConversationStore` 新增 `load_with_revision(memory_id, limit) -> (messages, revision)`
    （默认退回 `(load, 0)`，兼容旧实现 / 测试替身）、
    `_write_cas(memory_id, messages, expected_revision) -> bool`（默认退回无条件
    `_save_locked`）；
  * `save` 在进程内写锁内执行 CAS 循环：`load_with_revision(limit=10_000)` →
    `_merge_messages` → 若 `message_id` 序列与库内完全一致则**幂等短路**
    （不写、`revision` 不变）→ `_assign_sequences` → `_trim` → `_write_cas`；
    冲突重读重试最多 3 次；
  * 新增 `SaveResult(persisted, revision, conflict, reason)`；重试耗尽
    `_raise_on_conflict=True` 抛 `ConcurrentWriteConflict`（Mongo strict），
    否则返回 `persisted=False, conflict=True, reason="concurrent_write_conflict"`；
  * `append(memory_id, message)` 收敛为 `save(memory_id, [message])`（同
    `message_id` 幂等不重复写）；
  * `_assign_sequences`：`sequence is None` 的消息按会话内最大序号递增分配，
    已有序号保留；`save` 合并后截断到 `max_messages`（保留最新）；
* **三种实现**：
  * `InMemoryConversationStore`：`_data[memory_id] = (messages, revision)`，
    `threading.Lock` 内 CAS；
  * `MongoConversationStore`：文档仍为 `{memoryId, content, version}`，写用
    `{"memoryId": key, "version": expected}` 条件更新 + `$inc version`；`expected=0`
    时先试 `version=0` 条件更新，未命中且文档确实不存在才 upsert 首写，已存在则
    判冲突；删除 `_versions` 本地版本缓存；strict 失败仍抛 `RepositoryUnavailable`；
  * `FileConversationStore`：文档格式升级为 `{"revision": n, "messages": [...]}`，
    原子替换写入，读取兼容旧纯列表格式（revision 按 0），`_write_cas` 在锁内比较
    revision；
  * `ResilientConversationStore`：透传 `load_with_revision` / `save` / `append`
    的返回值与降级语义。

### 2.3 `MemoryService`（`memory/service.py`，新建）

* 无状态、可并发共享（与 B2/B3 协作者约定一致），存储实例按调用传入；
* `new_turn_id()`：`turn-{hex}`，每次 Run 独立；
* `load_history(store, memory_id, limit=20) -> LoadedHistory(messages, revision,
  incomplete_turn_ids)`：兼容仅实现 `load` 的旧存储；识别未完成 Turn 并告警；
* `find_incomplete_turn_ids(messages)`：按 `turn_id` 分组（旧消息无 `turn_id`
  不参与），完整 Turn = 有 user + 有 assistant + 所有 `assistant.tool_calls`
  的 id 都有对应 `tool_call_id` 结果；否则记为未完成（仅识别、不删改历史）；
* `persist_turn(store, memory_id, messages, turn_id=None) -> SaveOutcome`：
  调 `store.save` 并翻译 `SaveResult`（兼容返回 `None` 的旧存储 / 测试替身）。

### 2.4 引擎贯穿与接线

| 文件 | 变更 |
|---|---|
| `runtime/run_context.py` | `RunContext` 新增 `turn_id`（`create` 生成 `turn-{hex}`）；`as_span_attributes` 带 `turn_id` |
| `runtime/state.py` | `TurnState` 新增 `run_id` / `turn_id`（不参与业务判定） |
| `runtime/persister.py` | `build(..., run_id=None, turn_id=None)`（缺省读 `state`）；`turn_id` 存在时生成确定性 `message_id`：`{turn_id}:user` / `{turn_id}:assistant:tools` / `{turn_id}:tool:{tool_call_id}` / `{turn_id}:assistant:final`，并写 `run_id`/`turn_id`；历史消息原样保留不重新编号；`turn_id` 为空保持旧随机 id 行为 |
| `runtime/engine.py` | 装配 `self.memory_service = MemoryService()`；`_run_body` 给 `state` 赋 `run_id`/`turn_id`；三个短路分支调用传 `run_ctx` |
| `runtime/engine_phases.py` | `_load_history` 走 `MemoryService.load_history`，`memory.load` span 记录 `revision` / `incomplete_turns`，未完成 Turn 计 `memory_incomplete_turn_total`；三个 `_short_circuit_*` 接收 `run_ctx` 并调 `_stamp_run_identity`；`_persist_and_extract` 委托壳传 `memory_service` / `metrics` |
| `runtime/run_finalizer.py` | `persist_and_extract` 经 `MemoryService.persist_turn` 落库；`persisted=False` → `result.degraded=True` + `DegradedEvent(component="memory", reason=...)` + `memory_save_not_persisted_total`，且**不触发画像抽取**；异常路径同样计指标 |
| `ops/metrics.py` | 新增 `memory_save_not_persisted_total`、`memory_incomplete_turn_total` |

### 2.5 兼容性说明

* `FakeStore` / `RecordingStore` 等测试替身只实现 `load` / `save`（返回 `None`）
  → `MemoryService` 自动兼容（revision=0、persisted=True），既有 991 条护栏零删改
  （仅 `test_phase5::test_merge_messages_keeps_both_sides_without_duplication`
  按新去重语义更新并补充「内容相同不同 message_id 都保留」断言）；
* `save` 从「覆盖式」改为「按 `message_id` 幂等合并」：不再丢库里更早的消息；
  重放不写、`revision` 不变；
* 事件序列 / metadata / 终态语义（B3-3）不变；B4 只新增身份字段与降级分支。

---

## 3. 验收：单测（`tests/unit/test_b4_memory_identity.py`，31 条）

| 组 | 覆盖用例 | 结果 |
|---|---|---|
| 消息身份 | 三字段往返；旧 dict 缺省 None；脏 sequence 容错（"abc"/bool/"9"） | PASS |
| 去重与序号 | 内容相同不同 message_id 两条都保存；sequence 单调且旧值保留；重放不写（`_write_cas` 仅 1 次）；`append` 幂等；并发 20 次 append 全保留且 sequence 1..20；截断保留最新序号 | PASS |
| CAS / 并发 | 两实例竞态：过期快照冲突 → 重读按 message_id 合并 → 6 条无丢失、Turn 连续、tool call/result 配对、sequence 1..6；strict 耗尽抛 `ConcurrentWriteConflict`；非 strict 耗尽返回 `persisted=False, conflict=True`；`clear` 重置 revision | PASS |
| File 存储 | 旧列表格式兼容（revision 0）；升级后文档 `{revision, messages}`；sequence 分配；同 message_id 重放不写 | PASS |
| MemoryService | `new_turn_id` 唯一；未完成 Turn 规则（仅 user / 仅 assistant / 缺 tool 结果 / 完整 / 旧消息忽略 / 顺序）；`load_history` 带 revision 且不伪造 assistant；兼容旧存储；`persist_turn` 翻译 persisted/conflict/None | PASS |
| Persister | 同 Turn 稳定 message_id（4 段）；不同 Turn 同内容 id 不相交；无 turn_id 保持随机；历史不重新编号 | PASS |
| 引擎贯穿 | 正常 run 落库带 turn_id/run_id/稳定 id/sequence/revision；两次相同"你好"落 4 条 2 个 Turn revision=2；问候短路带身份；医疗安全短路带身份；`_load_history` 计未完成 Turn；遗留未完成 Turn 不破坏下一轮落库；记忆未持久化 → memory 降级事件 + 指标 + 不触发画像 + 任务仍 `SUCCEEDED`（`task_unknown_total=0`） | PASS |

**全量回归**：`1022 passed / 6 skipped / 1 warning / 25.73s / EXIT=0`；
`ruff check --select E9,F63,F7,F82,F811 xiaozhi/ tests/` 通过；`compileall` 通过。

---

## 4. 真机验收（双实例，2026-12-27）

启动方式：`python run.py --port 8082`（默认）与
`TASK_TRACKING_ENABLED=true REQUIRE_STARTED_FOR_WRITES=true python run.py --port 8083`；
Mongo（Docker 27017）与 MySQL（3306）均可用。验证脚本 `/tmp/b4_verify.py`，
结果 `/tmp/b4_verify_result.json`。

| 实例 | 场景 | 结果 |
|---|---|---|
| 8082 | 同一 session 连续两次发送相同消息「你好」 | 两次均 200；Mongo `chat_messages` 文档 `version=2`、4 条消息（user, assistant, user, assistant）；两个不同 `turn_id`（`turn-58b9…` / `turn-79c8…`）；`message_id` 为 `{turn_id}:user` / `{turn_id}:assistant:final`；`sequence=[1,2,3,4]`；`run_id` 每 Turn 独立 | PASS |
| 8082 | 指标增量 | `requests_total +2`、`greeting_fast_path_total +2`、`memory_save_not_persisted_total 0`、`memory_incomplete_turn_total 0` | PASS |
| 8082 | `/trace/{trace_id}` | 200 | PASS |
| 8083 | 问候消息 | 200；文档 `revision=1`、2 条带 `turn_id`/`run_id`/`message_id`/`sequence` | PASS |
| 8083 | 「查询呼吸内科还有号源吗」（含工具调用） | 200；文档 `revision=1`、4 条：`user` / `assistant(tool_calls)` / `tool(call_67fqqldg)` / `assistant(final)`，同一 `turn_id`/`run_id`，`message_id` 依次 `:user` / `:assistant:tools` / `:tool:call_67fqqldg` / `:assistant:final`，`sequence=[1,2,3,4]` | PASS |
| 8083 | 任务生命周期 | 任务 `SUCCEEDED`；工具 `查询是否有号源` `SUCCEEDED` 且 `ended_at` 非空；`task_events` 恰 `task_started, tool_finished, task_finished` | PASS |
| 8083 | 指标增量 | `memory_save_not_persisted_total 0`、`memory_incomplete_turn_total 0` | PASS |
| 8082 / 8083 | 日志坏标记 | 两文件 37 / 52 行，`Traceback` / `GeneratorExit` / `async generator ignored` / `RuntimeError` / `ERROR` 均为 0 | PASS |

---

## 5. 语义澄清与已知边界

1. **重放 ≠ 重发**：同一 Turn（相同 `turn_id` → 相同 `message_id`）重放/重试是
   幂等去重；用户两次发送同一句话是两次独立 Run（不同 `turn_id`），两条消息都
   保存 —— 与方案「不同请求即使内容相同也不合并」一致；
2. **保存语义**：`save` 由覆盖式改为「按 `message_id` 合并」—— 不再丢库里更早
   的历史；`max_messages` 截断保留最新；重放不产生写入、`revision` 不变；
3. **未完成 Turn 只识别不改写**：历史消息是不可变事实；`find_incomplete_turn_ids`
   仅识别（user 无 assistant、tool_calls 缺 tool 结果等），`load_history` 返回
   清单 + 告警 + `memory_incomplete_turn_total`，不删消息、不伪造 assistant；
4. **「记忆未保存」与「业务写未知」不混**：前者是 `DegradedEvent(component="memory")`
   + `result.degraded=True` + `memory_save_not_persisted_total`，任务终态仍按业务
   事实判定（如 `SUCCEEDED`）；后者由 `state.has_unknown_write` → 任务 `UNKNOWN`
   表达（B3-3）；
5. **Mongo 首写 upsert 边界**：`expected=0` 时先条件更新、确认文档不存在才
   upsert；若生产集合未对 `memoryId` 建唯一索引，极端并发首写仍可能依赖 Mongo
   自身语义（与 B4 前一致，未引入新的重复风险，也未在本批新增索引 DDL）；
6. **File 存储**：单机降级实现，CAS 仅进程内锁 + revision 文件字段；跨实例
   一致性由 Mongo 承担；旧列表格式文件首次写入后升级为 `{revision, messages}`；
7. **`save` 每请求多一次读**：CAS 需要读当前版本与消息身份序列（Mongo 一次
   `find_one`），B4 以正确性优先，未做缓存优化。

---

## 6. 下一批（B5）入口

* 按方案 Phase 2.3 与批次表 B5（画像任务、可信 key、删除 tombstone）：
  受控画像抽取任务管理器（并发上限 / 超时 / 异常记录 / shutdown 收尾）、
  删除从自由文本提取身份证号选画像的逻辑（改服务端可信 profile key，
  fail-closed）、HMAC 派生 `user_key`、删除 tombstone 与 Milvus 删除可重试/可观测；
* 全量回归基线 **1022 passed / 6 skipped**，ruff 窄规则集 + compileall 通过；
* 后续仍按序 B6（`ToolDefinition.effect` 契约）→ B7 → B8（摘要角色降级 / token
  预算）→ B9 后置，B1–B8 完成后按方案 §6 做阶段性冻结再决定形态 A / C。
