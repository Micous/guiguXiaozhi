# 主体 Agent 整改 · 冻结后已知边界缺陷修复：检索超时熔断与 Token 估算校准

> **冻结基线**：`11a5244`（B0–B8 阶段性冻结复核与形态决策，1107 passed / 6 skipped）
> **交付时间**：2026-12-27
> **文档性质**：用户选择解冻方向「修复已知边界缺陷（推荐）」后的定点修复交付（Task #26）。
> **边界原则**：只修 B5/B8 真机暴露的两项已知边界缺口，**不引入新架构、不重启批次重构、
> 不改变工具/任务/信任模型语义**；修完即回到阶段性冻结状态。

---

## 1. 修复目标与范围

1. **稠密检索超时与熔断**：B5 真机时发现 Milvus 容器异常会导致 pymilvus 同步重试把请求阻塞
   约 **3.5 分钟**。目标：请求侧有明确有界等待，故障期快速降级到 BM25 稀疏检索，并用跨请求
   熔断器限制对 Milvus 的连续打击和滞留线程堆积；
2. **Token 估算系数校准**：B8 / 冻结基线真机两次观测估算值系统性低估约 20%
   （`estimated=2631` vs `prompt_tokens=3158`；`estimated=2589` vs `prompt_tokens=3114`）。
   目标：让离线估算更保守、更贴近真实 `prompt_tokens`，降低低估导致的超窗风险；
3. **验收**：16 条定向护栏测试、全量回归、三实例真机故障注入与校准对照通过。

---

## 2. 核心变更

### 2.1 向量检索有界等待 + 熔断降级

| 文件 | 变更 |
|---|---|
| `xiaozhi/retrieval/vector_store.py` | `MilvusVectorStore` 新增 `timeout: float = 2.0` 参数；惰性创建 `MilvusClient(uri=self.uri, timeout=self.timeout)`，替代默认 `timeout=None` 的长重试 |
| `xiaozhi/retrieval/hybrid.py` | `HybridRetriever` 新增 `dense_timeout_seconds=2.5`、`dense_breaker`、`metrics` 可选参数与 `last_degrade_reason`；同步 `vector_store.search` 改经 B3-1 有界 IO 执行器 `run_sync_io(..., wait_timeout=dense_timeout_seconds)` 调度；超时/异常分别计入 `retrieval_dense_timeout_total` / `retrieval_dense_failed_total` 并 `record_failure()`，降级为纯稀疏检索；熔断打开时直接 `breaker_open` 短路；`asyncio.CancelledError` 不捕获、不计入熔断失败 |
| `xiaozhi/retrieval/rag.py` | `RagService` 持有跨请求共享的 `dense_breaker`（`CircuitBreaker(name="rag_dense")`）与 `metrics`；`retrieve()` 在 `retrieval.search` span 写入 `dense_degrade_reason`、`dense_breaker_state`（降级时另加 `retrieval_dense_degraded_total` 计数），并同步 gauge `retrieval_dense_breaker_open`；上层 `retrieve(...) -> List[HybridHit]` 接口不变 |
| `xiaozhi/ops/metrics.py` | 新增计数器 `retrieval_dense_timeout_total`、`retrieval_dense_failed_total`、`retrieval_dense_breaker_open_total`、`retrieval_dense_degraded_total`（及 gauge `retrieval_dense_breaker_open`） |
| `xiaozhi/config.py` / `xiaozhi/application.py` | 新增 `milvus_timeout_seconds=2.0`、`rag_dense_timeout_seconds=2.5`、`rag_dense_breaker_threshold=3`、`rag_dense_breaker_recovery_seconds=30.0` 并在组合根装配；生产配置门禁无新增豁免 |

### 2.2 Token 估算系数校准

* `xiaozhi/models/parser.py::estimate_tokens_approx`：
  * 旧口径：`ascii / 4 + cjk / 1.7 + 1`（约 `0.25*ascii + 0.588*cjk`）；
  * 新口径：`ascii / 3.3 + cjk / 1.4 + 1`（约 `0.303*ascii + 0.714*cjk`），约为旧口径的 **1.21 倍**，
    与真机低估约 1.2 倍对齐；方向为**略高估（保守）**，宁可提前裁掉可选资料也不低估挤爆窗口。
* **刻意不改 `retrieval/chunker.py::estimate_tokens`**：分块器估算用于向量块切分边界与 chunk ID，
  若同步修改会改变既有 Milvus 索引块边界并触发重灌库。本批只校准「模型请求预算」口径，两者解耦，
  `parser.py` 文档字符串已明确说明。

### 2.3 既有测试调整

* `tests/unit/test_context_budget.py::test_summarizer_prepends_summary_when_trimming`：
  估算系数上调后，预算 120 下摘要放不下；将预算调整为 140，仍保留「发生裁剪 + 摘要放得下 +
  摘要为不可信 `Role.USER` 且 `trust_level=untrusted_summary`」的断言语义。

---

## 3. 验收：单测（`tests/unit/test_postfreeze_retrieval_timeout_and_token_calibration.py`，16 条）

| 组 | 覆盖用例 | 结果 |
|---|---|---|
| 客户端超时 | `MilvusClient` 收到显式 `timeout`（自定义 1.5s / 默认 2.0s） | PASS |
| 有界等待与降级 | 慢 store 0.4s 在 `dense_timeout_seconds=0.05` 下于 <0.3s 返回稀疏结果，原因 `dense_timeout`，计数器 +1；store 抛错返回稀疏结果并记 `dense_error`；`CancelledError` 原样抛出且不计入熔断失败 | PASS |
| 熔断与恢复 | 连续失败达阈值后熔断打开，`allow()` 拦截时不再调用 store，原因 `breaker_open`；恢复窗口后 half-open 试探成功自动闭合且 `last_degrade_reason` 清空 | PASS |
| RagService 可观测与隔离 | 检索降级原因/熔断状态写入 span 与 gauge；不同 `RagService` 实例熔断器相互独立（无跨实例状态污染） | PASS |
| Token 校准 | 中文/英文/JSON/纯 ASCII/纯中文样本估算为旧口径 1.15~1.30 倍且恒不低于旧值；两组真机偏差按 1.2 倍收敛；`ContextAssembler` 使用校准估算且 `ContextManifest` 角色/偏差正常 | PASS |

* **定向回归**：新增文件单跑 `16 passed in 0.36s`；
* **全量回归**：`1123 passed / 6 skipped / 1 warning / 26.62s / EXIT=0`；
* **静态检查**：`compileall` 通过；`ruff check --select E9,F63,F7,F82,F811 xiaozhi tests` 通过。

---

## 4. 真机验收（三实例隔离验证，2026-12-27）

依赖（MySQL / Mongo / Redis / Milvus 19530 / Ollama qwen2.5:7b）均在线；通过 `--port` 与
环境变量启动隔离实例（8096 / 8097 / 8098），不触碰既有 8081 后端；验证结束后全部停止，
端口已确认释放。真机脚本与结果保存在 `/tmp/verify_*.py`、`/tmp/postfreeze_verify.json`、
`/tmp/verify_8098_result.json`。

### 4.1 启动期 Milvus 不可达（实例 8096）

* 环境：`MILVUS_URI=http://127.0.0.1:19599`（无人监听）、`RAG_INGEST_ON_STARTUP=false`；
* 结果：`mount_readonly` 从 `13:38:00.15` 到 `13:38:02.84` **仅约 2.7s 完成降级判定**并正常启动
  （修复前同类场景 pymilvus 重试阻塞约 3.5 分钟）；
* 说明：挂载失败置 `rag._degraded=True`，后续聊天 `retrieve()` 直接返回空知识列表（走 BM25 为空的
  降级路径），3 次问答全部成功（23.03s / 18.64s / 18.21s，耗时来自 Ollama 生成）。

### 4.2 运行期 Milvus 掉线（实例 8098，TCP 代理故障注入）

* 环境：本地 TCP 代理 `127.0.0.1:19598 → 19530`，8098 以 `MILVUS_URI=http://127.0.0.1:19598`
  正常挂载 33 个知识块（BM25 索引已建好）；启动后**停掉代理进程**模拟 Milvus 运行期掉线；
* 结果：4 次连续对话全部成功并返回稀疏知识片段，无 3.5 分钟阻塞；内层 `RagService.retrieve`
  的 `retrieval.search` span 与指标如下：

| 轮次 | trace | 内层检索 span 耗时 | `dense_degrade_reason` | 检索后 `dense_breaker_state` | 稀疏命中 |
|---|---|---|---|---|---|
| 1 | `78d683d75ec7ab3cec2e777c3cfd77f6` | 2583.93ms | `dense_timeout` | `closed`（第 1 次失败） | 2 |
| 2 | `90168c83730a71704ad2ec113c465557` | 2634.4ms | `dense_timeout` | `closed`（第 2 次失败） | 2 |
| 3 | `5770d3c9331d45c5d75ecff4a68e078f` | 2750.07ms | `dense_timeout` | `open`（第 3 次失败触发熔断，日志 `熔断器 rag_dense 打开，30.0 秒内直接降级`） | 2 |
| 4 | `84e3d487e2ac259c2c396fc06be723a2` | 2596.01ms | `dense_timeout` | `open`（距第 3 次检索已逾 50s LLM 生成 > 30s 恢复窗口，故走 half-open 试探并再次超时熔断） | 2 |

* 最终指标：`retrieval_dense_timeout_total=4`、`retrieval_dense_degraded_total=4`、
  gauge `retrieval_dense_breaker_open=1`；
  `retrieval_dense_breaker_open_total=0` 符合真机时间线（两次检索间隔被 LLM 生成拉长超过
  30s 恢复窗口，第 4 次进入 half-open 而非 OPEN 短路）；熔断打开态下的 `allow()` 短路行为由单测覆盖。

### 4.3 Token 估算偏差对照（实例 8097，Milvus 正常）

同一条用户输入「医院就诊流程是什么？」与 B8 真机对照：

| 轮次 | B8 校准前 `estimated` | B8 校准前实际 `prompt_tokens` | B8 偏差 | 校准后 `estimated` | 校准后实际 `prompt_tokens` | 校准后偏差（实际−估算） |
|---|---|---|---|---|---|---|
| 首轮 | 2589 | 3114 | +525（低估 16.8%） | 3140 | 3114 | **−26（保守高估 0.83%）** |
| 带 1 轮历史 | — | — | — | 3344 | 3289 | **−55（保守高估 1.67%）** |

* 结论：估算从「低估 525 token」收敛到「略高于真实值 26~55 token（<2%）」，既消除了系统性低估，
  又处于 512 token 模型窗口安全余量之内。

---

## 5. 语义边界与已知残余（如实记录）

1. **请求不被阻塞 ≠ 工作线程立即退出**：`run_sync_io(..., wait_timeout=2.5)` 停止的是本地等待，
   已提交到 `BoundedIOExecutor` 的 pymilvus 调用无法强杀。真机日志证实：请求在 2.5s 返回降级后，
   后台线程内 pymilvus `list_collections` 仍按自身 `Retry run out of 75 retry times` 策略在后台跑了
   约 **3 分 31 秒**（`21:51:09` → `21:54:41`）才退出；`MilvusClient(timeout=2.0)` 只约束单次 RPC，
   不能约束 pymilvus 内部的整个重试包装器。
   * 影响控制：熔断器把每轮失败期间的并发稠密尝试限制在阈值（默认 3）以内，之后每 30s 只放行 1 次
     half-open 试探，因此滞留线程数有界、不会随请求量无限放大；同时 `milvus_timeout_seconds` 已把
     启动期不可达探活的整体等待从约 3.5 分钟压到约 2.7 秒。
   * 若未来要求后台线程也在秒级退出，需改用 gRPC 原生 `rpc_timeout` 透传到 `list_collections` 等
     底层调用或专用隔离线程池；当前不属于本批范围。
2. **本机环境代理干扰 pymilvus**：故障注入日志中 pymilvus gRPC 曾走系统 HTTP 代理并报 `HTTP proxy
   returned response code 502`（本机 shell 设置了代理环境变量）；后续真机排查 Milvus 异常时可配合
   `NO_PROXY=127.0.0.1,localhost` 排除代理干扰。
3. **启动即降级不触发熔断**：若 Milvus 在启动期就不可达（`rag._degraded=True`），`RagService.retrieve`
   沿用一期语义直接返回 `[]`，不调用 `HybridRetriever`；本批修复针对的是运行期 Milvus 掉线/慢响应。
4. **估算仍是离线近似**：`estimate_tokens_approx` 不是精确 tokenizer；当前实测偏差 <2% 且方向保守，
   `llm.chat` span 与 `ContextManifest.token_deviation` 继续保留真值观测，必要时可再微调。

---

## 6. 冻结状态恢复声明

两项已知边界缺陷已完成定点收口并回归全绿（`1123 passed / 6 skipped`）。按用户选择的解冻范围，
不继续追加架构重构：工程回到 B0–B8 阶段性冻结基线之上，形态 A（内网演示 / 教学演示）不受影响；
形态 B / C 仍受外部身份源、真实 HIS 对账与合规审批约束。
