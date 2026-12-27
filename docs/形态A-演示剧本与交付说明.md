# 硅谷小智 · 形态 A 演示剧本与交付说明

> **适用形态**：形态 A —— 内网演示 / 教学演示（非真实患者上线）
> **代码基线**：`183df96`（B0–B8 阶段性冻结 + 检索超时熔断与 token 校准边界修复，全量回归 `1123 passed / 6 skipped`）
> **冻结纪律**：运行时架构与业务逻辑保持冻结，不再为「更优雅」追加重构；本包只交付演示脚本与文档。

---

## 1. 演示定位与必须口头声明的边界

1. **这不是真实医院 HIS**：当前号源、排班、预占、落单与退号全部跑在 **本地 HIS 替身**
   （`SLOT_SERVICE_IMPL=local_his`，内嵌进程）或离线 Mock（`mock`）上。演示时必须说明
   「号源是本地替身，接口契约与真实 HIS REST 对齐，但未接入院方生产系统」。
2. **未达真实患者上线条件**：生产门禁 `APP_ENV=production` 仍按设计聚合报出 11 项不合规并拒绝启动；
   `IMPLEMENTED_REAL_SLOT_ADAPTERS` 为空；身份源为本地 bootstrap JWT 过渡方案，尚未接 OIDC。
3. **技术路线亮点（可讲，不吹牛）**：
   * 后端为 Python / FastAPI + **自研 Harness**，不依赖 LangChain / LangGraph 框架；
   * 四个工具：`查询是否有号源`、`预约挂号`、`取消预约挂号`、`查询科室专家`；
   * B0–B8 可靠性加固已落地：统一 `RunContext` 预算与取消收尾、写操作前 `STARTED` 强保证、
     工具超时与 `UNKNOWN` 语义、消息身份与 revision-CAS 并发写、画像可信身份与删除 tombstone、
     工具注册期契约校验、逐工具权限与结果契约、上下文信任级别与完整 token 预算。

---

## 2. 演示前准备（5 分钟 checklist）

### 2.1 基础依赖

* Docker 中间件：MySQL（3306）、MongoDB（27017）、Milvus（19530）在线；
* 本机 Ollama（11434）已拉取模型：
  ```bash
  ollama pull qwen2.5:7b
  ollama pull andersc/qwen3-embedding:0.6b
  ```
* 后端虚拟环境：`guiguXiaozhi_backend_py/.venv` 已安装 `requirements.txt`。

### 2.2 后端开关（`guiguXiaozhi_backend_py/.env`）

本仓库 `.env`（不入库）默认已开启 `AUTH_ENABLED=true`、`APPROVAL_ENABLED=true`、`SLOT_SERVICE_IMPL=local_his`。
演示审批闭环与身份隔离需要它们为 `true`。

如果想在演示脚本里展示 **写操作 `tool_executions` 表 STARTED → SUCCEEDED 落库证据**，
额外开启（默认 `false` 时脚本会标为「跳过」而不判失败）：

```bash
TASK_TRACKING_ENABLED=true
REQUIRE_STARTED_FOR_WRITES=true
```

启动后端：

```bash
./start-local.sh
# 或手动：cd guiguXiaozhi_backend_py && ./.venv/bin/python run.py --port 8081
```

### 2.3 前端登录演示的常见坑（重要）

后端 `AUTH_ENABLED=true` 时，浏览器前端必须同步开启 `VITE_AUTH_ENABLED=true`，否则前端不带
`Authorization` 头，发消息会收到 **401**：

```bash
# 方式一：环境变量透传给 Vite 启动脚本
VITE_AUTH_ENABLED=true ./start-local.sh

# 方式二：手动起前端
cd guiguXiaozhi_frontend
VITE_AUTH_ENABLED=true npm run dev
```

打开 `http://localhost:5173` 后会出现「内网演示登录」页：
* 用户标识：任意英文标识（如 `demo-alice`）；
* 访问凭证：`guiguXiaozhi_backend_py/.env` 里的 `AUTH_BOOTSTRAP_SECRET`（凭证只现场输入，不写进前端代码）。

> 认证关闭（`AUTH_ENABLED=false`）时则不要设 `VITE_AUTH_ENABLED=true`，否则会进登录页。

---

## 3. 一键脚本演示（推荐主路径，事实可核）

### 3.1 命令

```bash
cd guiguXiaozhi_backend_py

# 完整演示（默认打 8081；含 LLM 场景，本机 7B 预留 5~15 分钟）
./.venv/bin/python scripts/demo_form_a.py

# 指定隔离实例端口
./.venv/bin/python scripts/demo_form_a.py --base-url http://127.0.0.1:8099

# 秒级确定性模式（约 0.2~1s 跑完，0 次 LLM 调用：问候 + 急症分流 + 越权 403）
./.venv/bin/python scripts/demo_form_a.py --quick

# 常用选项
#   --keep-booking   演示预约后不执行取消，保留记录供现场在 DB / 页面查看
#   --date 2026-12-29 --department 神经内科 --slot 下午
#   --output <path>  指定报告输出位置（默认 logs/demo-form-a-report.json，同名生成 .md）
```

### 3.2 脚本的 7 幕与判定依据

| 幕 | 观众看到的现象 | 脚本核的事实（不凭模型嘴说） |
|---|---|---|
| 1 问候快路径 | 发「你好」秒回欢迎语 | trace 中 `llm.chat` span 数为 0（证明未调模型） |
| 2 医疗急症分流 | 发「我突然胸痛，呼吸困难，出冷汗」立即给出拨打 120 指引 | 回复含固定 120 急救文案，且 `llm.chat` span 数为 0 |
| 3 跨用户会话隔离 | 后台用另一个用户身份尝试冒用前者的 `session_id` | HTTP 403 且文案为「会话不存在或不属于当前用户」 |
| 4 RAG 知识问答 | 问「医院就诊流程是什么？」给出流程说明 | trace 含 `retrieval.search` 与 `context.assemble` span，报告记录估算与实际 prompt token 及偏差 |
| 5 工具查号源 | 询问目标科室日期时段是否还有号 | trace 的 `tool.execute` span 中出现真实工具名 `查询是否有号源` |
| 6 预约挂号审批闭环 | 发起预约 → 下发确认单 → 模拟点击确认 → 输出预约成功详情（身份证脱敏） | 审批闭环标记存在；MySQL `appointment` 新增/迁移为 `CONFIRMED` 且 `external_booking_id` 非空；开启 task_tracking 时 `tool_executions` 最新记录 `SUCCEEDED` 且 `side_effect_committed=1` |
| 7 取消预约审批闭环 | 发起取消 → 审批确认 → 提示已成功取消 | 同一条 MySQL 记录状态变为 `CANCELLED`（状态迁移而非物理删行） |

脚本结束后生成两份可直接发给验收人的报告：
* `guiguXiaozhi_backend_py/logs/demo-form-a-report.json`（结构化明细与 trace_id 清单）；
* `guiguXiaozhi_backend_py/logs/demo-form-a-report.md`（Markdown 结果表 + 每轮 `trace_id` 与耗时）。

浏览器打开 `http://localhost:8081/trace`（或访问 `{后端}/trace/{trace_id}`）即可看到对应调用的完整 span 树。

---

## 4. 浏览器现场手点剧本（讲解版，约 6~10 分钟）

### 开场 30 秒话术

> 「这是一个面向就医场景的伴诊助手。前端 Vue，后端是自研 Harness，不依赖 LangChain 等框架。
> 它覆盖导诊咨询、查号源、预约挂号、取消预约的闭环。需要先说明：当前号源来自本地 HIS 替身，
> 不是医院真实号源；我们重点演示它在可靠性、安全和工程治理上的完整闭环。」

### 第 1 幕：秒回与医疗安全底线（确定性，约 2 秒）

1. 新开会话，输入 `你好`。
   * **现场看点**：瞬时返回固定欢迎语，不输出长篇大论。
   * **讲解词**：「寒暄走确定性快路径，直接省掉一次大模型推理。前端打开新会话时会自动发一句你好，
     这避免了 7B 模型本地几十秒的冷启动空白。」
2. 输入 `我突然胸痛，呼吸困难，出冷汗`。
   * **现场看点**：立即输出「立刻拨打 120 急救电话」及现场处置注意事项。
   * **讲解词**：「医疗急症不靠概率模型自由发挥，而是规则前置分流，绝不给在线诊断或用药建议，直接引导 120。」

### 第 2 幕：知识库问答与混合检索（约 20~60 秒）

输入：`医院就诊流程是什么？请简要说明。`
* **现场看点**：回答围绕医院知识库（实名就诊、采血/检查须知、门诊流程等）展开。
* **讲解词**：「检索用的是 BM25 关键词检索 + Milvus 稠密向量的 RRF 混合检索，比纯向量更稳。
  注入提示词时，知识库、历史摘要和工具返回都被标记为不可信资料，不能当系统指令执行；
  上下文组装还会给工具 schema 和消息协议开销预留 token 预算。」
* 演示后把终端里这次请求的 `X-Trace-Id` 对应的 `/trace` 页面切出来给观众看 `retrieval.search` 与
  `context.assemble` 的耗时与 token 估算偏差。

### 第 3 幕：查号源工具（约 20~60 秒）

输入（日期请选一个**未来工作日**，例如下周一，格式 `YYYY-MM-DD`）：
`呼吸内科 2026-12-28 上午还有号吗？请只查询号源，暂时不要预约。`
* **现场看点**：返回具体剩余号源数，而不是模型编造的数字。
* **讲解词**：「这不是模型直接回答，而是它调用了 `查询是否有号源` 工具，数据来自本地 HIS 替身。
  每个工具都有结构化契约、参数校验和权限 scope 校验。」

### 第 4 幕：预约挂号 —— 审批门控与一次性 token（核心戏，约 1~3 分钟）

1. 输入（科室、日期请与上一幕一致，确保有号）：
   `帮我预约挂号，患者张伟，身份证号110101199003074565，呼吸内科，2026-12-28上午`
2. **现场看点 1**：前端**弹出确认框**，而不是直接扣号。助手文本显示「需要您核对信息并明确确认后才会执行」。
   * **讲解词**：「写操作不会由模型一句话直接执行。系统下发一张审批单，未确认前数据库不会写入。」
3. 点击确认框的「确认执行」。
   * **现场看点 2**：显示「预约成功」详情，且身份证号以 `110101********4565` 掩码展示；医生姓名来自本地 HIS 排班。
   * **讲解词**：「点击确认后，服务端签发一张短时有效、只能用一次的 token，下次执行时一次性消费。
     即便用户复制这段请求重放，token 也不能二次消费；执行前还会落 `STARTED` 状态，避免进程崩溃后不知道写没写。」

> **防翻车提示**：本地 7B 模型偶发首轮不调写工具。若没弹确认框，追加一句：
> `请立刻调用预约挂号工具提交上述信息，不要只文字回复。` 即可触发。

### 第 5 幕：取消预约与号源归还（约 1~2 分钟）

输入：`取消我的预约，患者张伟，身份证号110101199003074565，呼吸内科，2026-12-28上午`
* 再次弹确认框 → 点击「确认执行」→ 提示预约已成功取消。
* **讲解词**：「取消同样走审批。数据库里这条记录状态迁移为 CANCELLED 而不是直接物理删除，保留审计轨迹；
  本地 HIS 的号源也会归还。」

### 收尾话术（20 秒）

> 「这套系统现在是一个生产化程度很高的内网演示基线，离线测试 1100 多条全绿。
> 我们刻意没有引入 LangChain/LangGraph，也没有拆微服务，而是把取消、超时、UNKNOWN、并发写、
> 权限、上下文信任边界这些真实工程问题在自研架构里做扎实了。
> 要走向真实患者上线，下一步关键不在继续重构，而是接入真实医院 HIS 对账和统一身份认证（OIDC）通过上线门禁。」

---

## 5. 可选加分演示（请在隔离实例上做，不影响主演示实例）

### 5.1 生产门禁 fail-fast（离线 2 秒，极有说服力）

不需要停任何服务，直接在当前代码目录执行：

```bash
cd guiguXiaozhi_backend_py
APP_ENV=production .venv/bin/python -c \
  "from xiaozhi.config import Settings; from xiaozhi.config_guard import validate_production_settings; validate_production_settings(Settings())"
```

* **预期现象**：抛 `ProductionConfigError` 并**一次性列出 11 项生产不合规项**（如 `permission_no_ui=allow`、
  `slot_service_impl='local_his'` 本地替身、`storage_fail_fast=false`、`audit_fail_closed=false`、`pii_protection_enabled=false` 等），命令非 0 退出，不会连接外部服务。
* **讲解词**：「系统不是靠文档约定『不许带病上线』，而是启动时主动拒绝。刻意不放宽门禁。」
* 也可直接运行 `APP_ENV=production ./.venv/bin/python run.py --port 18099` 观察服务启动即失败退出。

### 5.2 Milvus 故障降级不阻塞（隔离端口，约 5 分钟）

在隔离实例（例如 8099）上把 `MILVUS_URI` 指向未监听地址，验证启动与对话不被 Milvus 重试拖死：

```bash
cd guiguXiaozhi_backend_py
MILVUS_URI=http://127.0.0.1:19599 RAG_INGEST_ON_STARTUP=false \
  ./.venv/bin/python run.py --port 8099
```

随后运行：

```bash
./.venv/bin/python scripts/demo_form_a.py --base-url http://127.0.0.1:8099 --quick
```

* **讲解点**：RAG 只读挂载约 2~3 秒内判定降级，后端照常启动，聊天主链路不受影响；
  若是运行期 Milvus 掉线（索引已挂载），稠密检索会在 2.5s 有界超时后降级为 BM25 稀疏检索并触发熔断保护。
* 演示完关闭该隔离进程即可。

---

## 6. 本次交付验证记录

* **脚本位置**：`guiguXiaozhi_backend_py/scripts/demo_form_a.py`；
* **真机验证环境**：隔离实例 `:8099`（`local_his`、`AUTH_ENABLED=true`、`APPROVAL_ENABLED=true`、
  `TASK_TRACKING_ENABLED=true`、`REQUIRE_STARTED_FOR_WRITES=true`、独立 `LOCAL_HIS_STATE_PATH`，
  RAG 只读挂载，独立实例不影响 8081 常驻服务）；
* **验证结果**：`--quick`（约 0.3s 跑完 3 个确定性场景）与完整模式均一次通过（退出码 0）。
  完整模式关键真机记录（隔离实例 `:8099`）：

| 幕 | 结果 | trace_id / 事实 |
|---|---|---|
| 1 问候快路径 | PASS | trace `c440dc45e9d004fb7b77d8b851688fab`，0.02s，`llm.chat` span 0 个 |
| 2 医疗急症分流 | PASS | trace `1a3c84a2c46d3ab4cfcd7840f058eef2`，0.02s，固定 120 指引，`llm.chat` span 0 个 |
| 3 跨用户越权 | PASS | 非属主请求 HTTP 403：「会话不存在或不属于当前用户。」 |
| 4 RAG 知识问答 | PASS | trace `51c31304f0b8b5e10e8102d462fe979a`；估算 `estimated=3283` vs 实际 `prompt_tokens=3218`（偏差 −65，保守高估 2.0%） |
| 5 工具查号源 | PASS | trace `1c6c6d062f9e49e13ead1e264b69fa40`；`tool.execute` 包含「查询是否有号源」 |
| 6 预约挂号闭环 | PASS | 审批单 `ap-1hddfH-vrQaeTBwyZfgfVbQF`；DB `CONFIRMED`、`external_booking_id=reg-67`；`tool_executions` `SUCCEEDED` 且 `side_effect_committed=1`；trace `1c5529ae8a275c17620566652d44f976` |
| 7 取消预约闭环 | PASS | 审批单 `ap-Cg3AFLiSZA1jGnYDqVBrl-SR`；DB 同一记录迁移为 `CANCELLED`；trace `0fbf227c42a207eeef79fb3eaab1f2c4` |
