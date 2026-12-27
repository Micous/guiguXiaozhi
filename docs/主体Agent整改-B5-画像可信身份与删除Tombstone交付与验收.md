# 主体 Agent 整改 · B5 交付与验收：画像可信身份、受控任务与删除 Tombstone

> **冻结基线**：`5558dee`（B4 消息身份 / Turn 关联 / revision-CAS，1022 passed / 6 skipped）
> **交付时间**：2026-12-27
> **文档性质**：Phase 2 / 批次 B5 交付物。落地《主体Agent生产化架构最终整改方案》
> Phase 2.3 与批次表 B5 行（画像任务、可信 key、删除 tombstone）。

---

## 1. 目标与边界（方案 Phase 2.3）

1. **受控画像后台任务**：抽取不再用无主 `asyncio.create_task` fire-and-forget，
   改 `ProfileTaskManager`（并发上限 / 单任务超时 / 队列上限与拒绝计数 / 指标 /
   shutdown 排空）；
2. **可信画像身份**：彻底删除从聊天文本 / 历史里找身份证号选画像的逻辑；
   只有服务端已验证 `Principal` + 服务端绑定表（`user_profile_binding`）解析出的
   `patient_ref`，经服务端密钥 HMAC-SHA256 派生 `user_key`（16 位 hex）；
   无绑定 / 无密钥一律 fail-closed（空 key → 不注入、不抽取、不写回）；
3. **抽取水位持久化**：`profile_extract_state` 表记录每用户已抽取消息数，
   服务重启后不重复抽取同一批消息；
4. **删除 tombstone**：`PENDING → MYSQL_DELETED → COMPLETED / FAILED`，
   删除**开始前**落 tombstone，active 期间禁止注入与抽取；MySQL 删除成功 ≠
   删除完成，必须等向量删除确认才置 `COMPLETED`；Milvus 失败保持 `FAILED`
   且可重试、可观测，绝不宣称删除完成；
5. **接口分离**：用户本人自助删除 `DELETE /v1/me/profile`（身份只来自 token +
   绑定表，请求体里的 `user_key` 一律忽略）与运维按 key 删除 `DELETE /profile/{user_key}` 分离；
6. **验收**：17 条 B5 护栏测试、全量回归、双实例真机（画像关 / 画像开）通过。

**明确不做**：`ToolDefinition.effect` 契约与注册期校验（B6）；SecureToolExecutor
与 Timeout / UNKNOWN 改造（B7）；摘要角色降级 / token 预算（B8）；身份权限生产化
（B9，含 OIDC/网关接入与绑定表管理接口）。

---

## 2. 核心变更

### 2.1 可信身份与 HMAC 派生

| 文件 | 变更 |
|---|---|
| `xiaozhi/config.py` | 新增 `profile_key_hmac_secret`（缺省回落 `profile_secret_key`）、`profile_task_max_concurrency=2`、`profile_task_timeout_seconds=30.0`、`profile_task_max_pending=64` |
| `xiaozhi/profile/store.py` | `derive_user_key(patient_ref, *, secret=None)` 改 HMAC-SHA256 取前 16 位；空标识 / 无密钥抛 `ProfileDisabledError`（**禁止裸身份证号或裸 SHA-256 降级**）；基类新增 `get_extract_watermark` / `set_extract_watermark`，`MySQLProfileRepository` 建 `profile_extract_state` 表（`last_message_count` 单调推进），`InMemoryProfileRepository` 同步实现 |
| `xiaozhi/profile/identity.py`（新建） | `ProfileKeyResolver`、`InMemoryProfileBinding`、`MySQLProfileBinding`（建 `user_profile_binding` 表，连接/查询异常 fail-closed 返回 None）；请求级 contextvar `profile_key_scope` / `set_profile_key` / `reset_profile_key` / `current_profile_key`，供引擎与收尾阶段传递可信 key |

```python
def derive_user_key(patient_ref: str, *, secret: Optional[str] = None) -> str:
    ref = str(patient_ref or "").strip()
    if not ref:
        raise ProfileDisabledError("缺少服务端可信患者标识，无法派生 user_key")
    if secret is None:
        settings = get_settings()
        secret = settings.profile_key_hmac_secret or settings.profile_secret_key
    if not secret:
        raise ProfileDisabledError("...禁止裸 SHA-256 降级")
    return hmac.new(secret.encode("utf-8"), ref.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
```

### 2.2 受控画像后台任务

| 文件 | 变更 |
|---|---|
| `xiaozhi/profile/tasks.py`（新建） | `ProfileTaskManager`：`asyncio.Semaphore` 并发上限、`asyncio.wait_for` 单任务超时、`max_pending` 队列上限与拒绝（拒绝时关闭协程避免未 awaited 警告）、异常/超时记录指标与日志、`shutdown(wait_seconds)` 排空并取消超时任务；`snapshot()` 可观测 |
| `xiaozhi/runtime/run_finalizer.py` | `persist_and_extract` 用 `task_manager.submit(profile_service.maybe_extract(...))` 取代无主 `create_task`；`profile_task_manager` 按调用传入，协作者仍无实例状态；在请求 task 内提交以继承可信 profile_key contextvar |
| `xiaozhi/runtime/engine.py` / `engine_phases.py` | 新增 `profile_task_manager=None` 构造参数与装配；委托壳透传 |
| `xiaozhi/application.py` | 装配 `profile_binding` / `profile_tasks`；`aclose()` 停机前排空 `profile_tasks.shutdown(wait_seconds=io_drain_timeout_seconds)` |
| `xiaozhi/ops/metrics.py` | 新增 9 个计数器：`profile_task_submitted/completed/failed/timeout/rejected_total`、`profile_inject_blocked_total`、`profile_extract_blocked_total`、`profile_forget_completed/failed_total` |

### 2.3 注入与抽取的 fail-closed

| 文件 | 变更 |
|---|---|
| `xiaozhi/profile/injector.py` | 删除 `_ID_CARD_RE` / `find_user_key`；`build_segment(user_input, history=(), *, profile_key=None)` 只认显式可信 key 或 contextvar；`history` 仅保留签名兼容，绝不用于找身份；无 key 或 tombstone active 返回空串并计 `profile_inject_blocked_total` |
| `xiaozhi/profile/service.py` | `maybe_extract` 仅对可信 key 抽取；抽取前后两次检查 tombstone（防止抽取期间发生删除）；水位持久化在 repository，新实例不重复抽取；抽取失败不影响主对话 |

### 2.4 删除 tombstone 与接口分离

| 文件 | 变更 |
|---|---|
| `xiaozhi/profile/tombstone.py`（新建） | `ForgetResult`（`completed` / `active` / `to_dict`）、`PENDING` / `MYSQL_DELETED` / `COMPLETED` / `FAILED` 状态机、`InMemoryProfileTombstoneStore` / `MySQLProfileTombstoneStore`（建 `profile_delete_tombstone` 表，仅白名单字段可更新，重启后仍可 `list_pending` 巡检重试） |
| `xiaozhi/profile/vector.py` | `ProfileVectorStore.delete_user` 默认不再静默返回 0，改抛 `NotImplementedError`；`MilvusProfileVectorStore.delete_user` 不再吞异常，失败直接抛出供 tombstone 置 `FAILED` |
| `xiaozhi/profile/service.py` | `forget_with_status` / `forget` / `forget_status` / `retry_forget`：入口先 `tombstone.ensure(key)` 落 PENDING；MySQL 失败保持 PENDING 可重试；向量失败保持 FAILED 并抛 `ProfileForgetIncompleteError`；成功后才置 COMPLETED |
| `xiaozhi/security/principal.py` | 新增 `PROFILE_SELF_FORGET_SCOPE = "profile:self_forget"` 并纳入 `DEFAULT_SCOPES`（所有已登录主体可删自己）；`PROFILE_FORGET_SCOPE` 仍仅授予运维主体（按 key 删除他人） |
| `xiaozhi/server/routes.py` | `generate()` 计算请求级可信 `profile_key` 并 `set_profile_key` / `reset_profile_key`（`getattr(container, "profile_binding", None)` 兼容既有测试替身）；新增 `DELETE /v1/me/profile` 与 `/api/v1/me/profile`；`DELETE /profile/{user_key}` 捕获 `ProfileForgetIncompleteError` 返回 409 + 状态 |

```python
async def forget_with_status(self, user_key: str) -> ForgetResult:
    state = self.tombstone.ensure(key)                      # 先落 PENDING（active）
    state = self.tombstone.update(key, attempts=state.attempts + 1, last_error="")
    if state.status == PENDING:
        removed = self.repository.delete(key)              # 失败保持 PENDING 可重试
        state = self.tombstone.update(key, status=MYSQL_DELETED, mysql_removed=removed)
    try:
        vector_removed = await self.vector_store.delete_user(key) if self.vector_store else 0
    except Exception as exc:
        return self.tombstone.update(key, status=FAILED, last_error=f"{type(exc).__name__}: {exc}")
    return self.tombstone.update(key, status=COMPLETED, vector_removed=vector_removed, last_error="")
```

---

## 3. 验收：单测

**新增 `tests/unit/test_b5_profile_reliability.py`（17 条）**：

| 组 | 覆盖用例 | 结果 |
|---|---|---|
| 可信身份 | 绑定解析 HMAC key / 未绑定与无密钥 fail-closed / MySQL 绑定连接异常 fail-closed / contextvar 作用域与 `create_task` 继承 | PASS |
| 注入器 | 聊天文本与历史含身份证号仍不能选画像（计 `profile_inject_blocked_total`）；contextvar 注入与 tombstone PENDING/FAILED 拦截、COMPLETED 放行 | PASS |
| 任务管理器 | 并发上限 1（1 运行 + 3 排队，总量有界）；超时 / 异常隔离计数；队列满拒绝并关闭协程；shutdown 后拒绝 | PASS |
| 抽取与水位 | 无 key / tombstone active 不调抽取；水位持久化后新实例不重复调 LLM；抽取期间出现 tombstone 则落库前二次拦截 | PASS |
| 删除 tombstone | 删除时 tombstone 已 active 且注入被拒；向量失败保持 FAILED + `ProfileForgetIncompleteError`、重试成功；MySQL 失败保持 PENDING、重试成功 | PASS |
| HTTP 路由 | `/xiaozhi/chat` 可信 key 只来自绑定（bob 文本含 alice 身份证号仍空 key）；自助删除忽略客户端自报 `user_key`；未绑定 404；向量失败 409 且运维按 key 删除同样 409；普通用户调运维接口 403 | PASS |

**既有测试更新**：`tests/unit/test_profile_injection.py`（显式传 `profile_key`、B5 红线说明）、
`tests/unit/test_profile_store.py`（HMAC 显式 secret + fail-closed 断言）；
`tests/security/test_bola.py` 无需改动（routes 用 `getattr` 兼容 fake container）。

**全量回归**：`1040 passed / 6 skipped / 1 warning / 26.89s / EXIT=0`；
`compileall` 通过；`ruff check --select E9,F63,F7,F82,F811 xiaozhi/` 通过。

---

## 4. 真机验收（双实例，2026-12-27）

启动方式：`python run.py --port 8082`（默认，画像关闭）与
`PROFILE_ENABLED=true PROFILE_SECRET_KEY=... PROFILE_KEY_HMAC_SECRET=... TASK_TRACKING_ENABLED=true REQUIRE_STARTED_FOR_WRITES=true python run.py --port 8083`；
MySQL / Milvus / Mongo / Ollama 均在线。验证脚本 `/tmp/b5_verify.py`，
结果 `/tmp/b5_verify_result.json`。

| 实例 | 场景 | 结果 |
|---|---|---|
| 8082 / 8083 | `/health` | 两实例 200 |
| 8083 | MySQL B5 三表 | `user_profile_binding`、`profile_delete_tombstone`、`profile_extract_state` 均由装配层自动建好 |
| 8082 | 画像关闭：`DELETE /v1/me/profile` | 404「画像功能未启用」，与一期行为一致 |
| 8083 | alice 绑定 `ID_CARD`，聊天文本里写别的身份证号 | `/trace/{trace_id}` 含 `profile_injected`；注入使用的是 alice 绑定 key 对应的 MySQL 事实（过敏史：青霉素） |
| 8083 | bob 未绑定，聊天文本写 alice 的身份证号 | `profile_inject_blocked_total +1`，未注入任何画像（红线成立） |
| 8083 | bob 自助删除 / alice 自助删除（请求体带伪造 `user_key`） | bob 404；alice 200，返回 `user_key=22b0155e88224bb3`（HMAC）、`removed=1`、`completed=true`，伪造 key 被忽略 |
| 8083 | tombstone 落库 | `status=COMPLETED`、`mysql_removed=1`、`vector_removed=-1`（Milvus 删除已执行）、`attempts=1` |
| 8083 | B5 指标 | `profile_inject_blocked_total=2`、`profile_extract_blocked_total=2`、`profile_task_submitted_total=4`、`profile_forget_completed_total=1`、`profile_forget_failed_total=0` |
| 8082 / 8083 | 日志坏标记 | `Traceback` / `GeneratorExit` / `async generator ignored` / `ERROR` 均为 0（最终验收窗口内） |

**真机过程中发现的环境问题**：验收中途 `milvus-standalone` 容器退出（Exited 80），
导致 pymilvus 同步重试 75 次约 3.5 分钟阻塞请求（RAG 与画像向量检索均受影响）；
重启容器后复验全绿。该现象属于依赖不可用时的同步客户端重试边界，非 B5 逻辑缺陷，
但已记录在 §5 已知边界，B7/B8 阶段可考虑为向量检索加超时与降级封装。
测试用绑定 / tombstone / 水位 / 画像行已全部清理。

---

## 5. 语义澄清与已知边界

1. **可信身份链**：`Bearer token → Principal.subject_id → user_profile_binding.patient_ref → HMAC(user_key)`；
   客户端请求体里的 `userId` / `patient_ref` / `user_key` / 聊天文本身份证号**全部不可信**；
2. **HMAC 密钥配置**：必须配置 `PROFILE_KEY_HMAC_SECRET`（或 `PROFILE_SECRET_KEY`），
   否则 `trusted_key_for` 返回空串，画像整体 fail-closed；轮换密钥需按新旧密钥双算迁移
   `user_key`（本批只提供 `derive_user_key(secret=...)` 显式参数用于迁移工具，不做自动重算）；
3. **绑定表管理**：`user_profile_binding` 只有服务端写入接口（本批为 MySQL 表 / 内存实现），
   尚无面向业务注册流程的 HTTP 管理端点（B9 身份权限生产化补齐）；
4. **自助删除 scope**：`profile:self_forget` 随 `DEFAULT_SCOPES` 授予所有已登录主体；
   运维按 `user_key` 删除仍要求 `profile:forget`（仅 `auth_ops_subjects`），
   两条接口权限不混用；
5. **进程内任务队列边界**：`ProfileTaskManager` 的队列在进程内，重启后未完成任务不自动重放
   （避免无界重复执行）；水位持久化保证下轮请求最多重抽一次且事实 upsert 幂等；
   若业务要求跨进程可靠执行，需再升级持久化队列 / Outbox；
6. **Milvus 不可用时的性能边界**：pymilvus 同步重试默认 75 次（约 3.5 分钟），
   会使 RAG 与画像向量检索长时间阻塞；B5 已在向量删除路径上把异常转成 tombstone `FAILED`
   可观测，但检索路径的超时/熔断封装留待 B7；
7. **画像默认关闭**：`profile_enabled=false` 时所有画像组件为 None，注入 / 抽取 / 删除接口均关闭，
   行为与一期完全一致。

---

## 6. 下一批（B6）入口

* 按方案 Phase 2.3 与批次表 B6（`ToolDefinition.effect` 契约与注册期校验）：
  工具注册时强制声明副作用类别（只读 / 写 / 外部副作用），
  使 `STARTED` 强保证、审批与任务终态语义有可校验的静态契约，消除「靠工具名猜副作用」；
* 全量回归基线 **1040 passed / 6 skipped**，ruff 窄规则集 + compileall 通过；
* 后续仍按序 B6 → B7（SecureToolExecutor / Timeout / UNKNOWN）→ B8（Context trust /
  summary / token budget）→ B9 后置，B1–B8 完成后按方案 §6 做阶段性冻结再决定形态 A / C。
