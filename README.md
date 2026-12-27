<div align="center">

# 硅谷小智 · Guigu Xiaozhi

**AI 智能伴诊助手 —— 用自然语言完成智能问诊、分导诊与预约挂号的完整 AI 应用**

![Spring Boot](https://img.shields.io/badge/Spring%20Boot-3.2.6-brightgreen)
![LangChain4j](https://img.shields.io/badge/LangChain4j-1.0.0--beta3-orange)
![Vue](https://img.shields.io/badge/Vue-3.5-blue)
![MySQL](https://img.shields.io/badge/MySQL-8.0-blue)
![MongoDB](https://img.shields.io/badge/MongoDB-6.0-green)
![Pinecone](https://img.shields.io/badge/Pinecone-Vector%20DB-purple)

**[中文版](#中文版) | [English Version](#english-version)**

</div>

---

## 中文版

### 目录

- [项目简介](#项目简介)
- [核心功能](#核心功能)
- [技术架构](#技术架构)
- [项目结构](#项目结构)
- [快速开始](#快速开始)
  - [本地一键启动（Ollama + Docker，推荐）](#-本地一键启动ollama--docker推荐)
  - [本地化改造说明](#本地化改造说明)
  - [Python 版后端（自研 Harness）](#python-版后端自研-harness)
  - [手动启动](#-手动启动不使用脚本)
- [核心机制解析](#核心机制解析)
- [API 文档](#api-文档)
- [测试](#测试)
- [项目亮点](#项目亮点)
- [Roadmap](#roadmap)
- [免责声明](#免责声明)

---

## 项目简介

**硅谷小智**是一款基于 [LangChain4j](https://github.com/langchain4j/langchain4j) 框架构建的智能 AI 伴诊助手，专为北京协和医院场景设计。患者无需理解复杂的医院流程，像聊天一样描述症状和需求，小智即可完成：

- **智能问诊**——基于临床实践给出病因分析、治疗方案与就医时机建议
- **AI 分导诊**——根据病情推荐最合适的科室
- **预约挂号**——通过对话查询号源、确认信息、完成预约与取消

项目完整集成了大语言模型（LLM）、检索增强生成（RAG）、工具调用（Function Calling）、流式输出与多轮对话记忆，是 LangChain4j 核心特性的一个端到端实战样例：一次对话即可覆盖"问诊 → 分导诊 → 挂号"的完整就医链路，全程无需人工介入数据库操作。

> 本项目为一个 AI 应用实战项目，号源查询等部分环节为演示实现（见 [Roadmap](#roadmap)），适合作为 LangChain4j + Spring Boot + Vue 全栈 AI 应用的参考实现。

---

## 核心功能

### 🩺 智能在线问诊

小智作为训练有素的医疗顾问，针对患者描述的健康问题，基于当前临床实践与研究提供：

- 病因分析与诊断方向建议
- 治疗方案与预防措施参考（含药品名称、剂量、疗程说明）
- 就医时机判断，明确指示是否需要进一步检查或现场就诊

### 🧭 AI 分导诊

根据患者描述的病情和就医需求，智能推荐最合适的科室，帮助患者快速找到正确的就医入口，减少科室间反复奔波。

### 📅 智能预约挂号

患者通过自然语言即可完成挂号全流程：

1. 实时查询目标科室、指定日期与时段（上午 / 下午）的号源情况
2. 自动收集姓名、身份证号、科室、日期、时段、医生等预约信息，**确认无误后才执行预约**
3. 防重复预约校验：相同科室 + 时段已有预约时自动拦截并提示

### ❌ 取消预约

通过对话即可快速取消已有预约，系统自动查询并删除对应记录，全程无需人工干预。

### 💬 多轮对话与记忆管理

- 借助 MongoDB 持久化聊天记忆，同一会话内上下文连贯
- 每个会话窗口最多保留最近 **20 条**消息
- 不同用户（`memoryId`）之间的记忆相互隔离，互不干扰

---

## 技术架构

### 架构总览

```mermaid
flowchart LR
    subgraph FE["前端 · Vue 3 + Element Plus"]
        UI["ChatWindow.vue<br/>聊天界面 · 流式渲染"]
    end

    subgraph BE["后端 · Spring Boot 3.2 + WebFlux"]
        CTRL["XiaozhiController<br/>POST /xiaozhi/chat"]
        AGENT["XiaozhiAgent · @AiService<br/>System Prompt + 工具 + RAG + 记忆"]
        TOOLS["AppointmentTools<br/>预约 / 取消 / 查号源"]
        RET["ContentRetriever<br/>向量检索 Top-1 ≥ 0.8"]
        MEM["ChatMemoryProvider<br/>窗口记忆 20 条"]
    end

    subgraph STORE["存储层"]
        MYSQL[("MySQL<br/>预约挂号记录")]
        MONGO[("MongoDB<br/>聊天历史")]
        PINE[("Pinecone<br/>医院知识库向量")]
    end

    subgraph LLM["模型层 · 可切换"]
        QWEN["百炼 Qwen<br/>qwen-max / qwen-plus(流式)"]
        DS["DeepSeek-V3<br/>百炼兼容模式"]
        OL["Ollama 本地<br/>deepseek-r1:1.5b"]
    end

    UI -->|"HTTP 流式 text/stream"| CTRL
    CTRL -->|"Flux&lt;String&gt;"| AGENT
    AGENT --> TOOLS
    AGENT --> RET
    AGENT --> MEM
    TOOLS --> MYSQL
    MEM --> MONGO
    RET --> PINE
    AGENT -->|"流式对话"| QWEN
    AGENT -.-> DS
    AGENT -.-> OL
```

### 技术栈

| 层次 | 技术选型 | 说明 |
|------|----------|------|
| 前端 | Vue 3.5 + Element Plus 2.8 + Vite 5 | 聊天 UI，HTTP 流式增量渲染，本地会话标识 |
| 后端框架 | Spring Boot 3.2.6 + WebFlux | RESTful API，`Flux<String>` 流式响应 |
| AI 框架 | LangChain4j 1.0.0-beta3 | AI Service、@Tool 调用、RAG、ChatMemory |
| 大模型 | 阿里云百炼 Qwen（qwen-max / qwen-plus） | 流式问答、文本嵌入（text-embedding-v3） |
| 兼容模型 | DeepSeek-V3（百炼兼容模式） | 通过 OpenAI 兼容接口接入 |
| 本地模型 | Ollama（deepseek-r1:1.5b） | 可选本地推理，离线场景支持 |
| 向量数据库 | Pinecone（AWS us-east-1） | 医院知识库向量存储，RAG 检索 |
| 会话存储 | MongoDB | 聊天历史持久化，多用户隔离 |
| 业务数据库 | MySQL + MyBatis-Plus 3.5.11 | 预约挂号记录 CRUD |
| 接口文档 | Knife4j 4.3.0（OpenAPI 3） | 后端接口在线测试与文档 |

### 一次对话的完整链路

以"挂号"为例：

```mermaid
sequenceDiagram
    participant U as 用户
    participant F as 前端 ChatWindow.vue
    participant B as 后端 XiaozhiController
    participant A as XiaozhiAgent
    participant P as Pinecone 知识库
    participant M as MongoDB 记忆
    participant T as AppointmentTools
    participant DB as MySQL 预约表

    U->>F: 描述症状，询问该挂什么科
    F->>B: POST /xiaozhi/chat {memoryId, message}
    B->>A: 流式调用 AI Service
    A->>P: RAG 检索相关科室知识
    A->>M: 读取该 memoryId 的历史对话
    A-->>F: 流式返回分导诊建议
    U->>F: "帮我预约 4 月 14 日上午 心内科 张医生"
    F->>B: POST /xiaozhi/chat
    B->>A: 识别预约意图
    A->>T: queryDepartment 查询号源
    A-->>F: 与用户确认预约信息
    U->>F: "确认预约"
    A->>T: bookAppointment（防重复校验）
    T->>DB: 写入预约记录
    A-->>F: 返回预约详情
```

---

## 项目结构

```
guiguXiaozhi/
├── guiguXiaozhi_backend/                    # 后端服务（Spring Boot 3.2）
│   ├── pom.xml                              # Maven 依赖（Spring Boot / LangChain4j BOM）
│   └── src/
│       ├── main/java/com/atguigu/java/ai/langchain4j/
│       │   ├── XiaozhiApp.java              # 启动类
│       │   ├── assistant/                   # AI Service 接口定义
│       │   │   ├── XiaozhiAgent.java        # ★ 主智能体（流式 + 工具 + RAG + 记忆）
│       │   │   ├── MemoryChatAssistant.java # 记忆功能示例
│       │   │   └── SeparateChatAssistant.java # 多用户隔离示例
│       │   ├── config/                      # Bean 装配
│       │   │   ├── OllamaConfig.java        # ★ 本地大模型（对话 / 流式 / 向量化）配置
│       │   │   ├── XiaozhiAgentConfig.java  # ChatMemoryProvider + RAG 检索增强
│       │   │   ├── EmbeddingStoreConfig.java# ★ Milvus 向量库 + 知识库灌入
│       │   │   └── MedicalServiceConfig.java# 院内系统装配（Mock 号源 / 真实专家检索）
│       │   ├── service/                     # 院内数据访问层
│       │   │   ├── SlotService.java         # ★ 号源查询接口（真实 HIS 扩展点）
│       │   │   ├── DoctorService.java       # ★ 专家名录接口
│       │   │   ├── mock/MockSlotService.java# ★ 号源 Mock 实现（调不通的外部接口）
│       │   │   └── impl/VectorStoreDoctorService.java # 专家名录（查 Milvus，真实检索）
│       │   ├── controller/XiaozhiController.java  # POST /xiaozhi/chat
│       │   ├── tools/                       # Function Calling 工具
│       │   │   ├── AppointmentTools.java    # ★ 预约 / 取消 / 查号源
│       │   │   └── CalculatorTools.java     # 计算器示例
│       │   ├── store/MongoChatMemoryStore.java  # ★ MongoDB 记忆持久化
│       │   ├── entity/ mapper/ service/     # 预约业务（MyBatis-Plus）
│       │   └── bean/                        # ChatForm / ChatMessages
│       └── main/resources/
│           ├── application.properties       # 模型 / 数据库 / 向量库配置
│           ├── xhaozhi-prompt-template.txt  # ★ System Prompt（角色与规则）
│           ├── knowledge/                   # ★ 本地知识库（启动时自动向量化写入 Milvus）
│           │   ├── 医院信息.md
│           │   ├── 科室信息.md
│           │   ├── 神经内科.md
│           │   └── doctors.md                # 专家名单（专家名录检索的数据源）
│           └── mapper/AppointmentMapper.xml
├── guiguXiaozhi_backend_py/                 # ★ 第二套后端（Python / FastAPI + 自研 Harness）
│   ├── run.py                               # 启动入口（默认 8081）
│   ├── PLAN.md                              # 重写方案（开工前文档，以代码为准）
│   ├── xiaozhi/
│   │   ├── runtime/engine.py                # Agent 主循环（重试 / 熔断 / 时间预算 / 质量门控）
│   │   ├── retrieval/                       # BM25 + 向量 RRF 混合检索、Milvus 灌库
│   │   ├── security/                        # 权限 / 校验 / 注入 / 护栏 / 安全执行器
│   │   ├── reliability/                     # 追踪、重试熔断、结构化日志、脱敏
│   │   ├── ops/                             # 指标、审计、健康检查 / 限流 / 优雅停机
│   │   ├── tools/                           # 4 个中文工具（预约 / 取消 / 号源 / 专家）
│   │   └── server/                          # FastAPI 路由 + 追踪可视化页
│   ├── scripts/                             # eval_rag.py / compare.py / e2e_appointment.py
│   ├── tests/                               # unit（离线）/ integration（真实依赖）/ eval
│   ├── Dockerfile · compose.yaml            # 容器化（复用宿主机中间件）
│   └── README.md                            # Python 版专属说明
├── guiguXiaozhi_frontend/                   # 前端（Vue 3 + Vite）
│   └── src/
│       ├── App.vue                          # 应用入口
│       ├── components/ChatWindow.vue        # ★ 核心聊天组件（流式渲染 / 会话管理）
│       └── main.js                          # Element Plus 注册
├── start-local.sh                           # ★ 本地一键启动（默认 Python 后端；--java / --with-java / --compare）
├── stop-local.sh                            # 停止本地服务
├── 改造进度与后续规划.md                     # ★ 两套后端的实施状态与交接文档
└── logs/                                    # 运行日志（backend.log / backend-py.log / frontend.log）
```

---

## 快速开始

### 🚀 本地一键启动（Ollama + Docker，推荐）

本仓库已改造为**完全本地化运行**：大模型走本机 Ollama，MySQL / MongoDB 走 Docker，
无需任何云端 API Key，也不需要 Pinecone 云端向量库。

```bash
# 1. 准备依赖（仅首次）
cd guiguXiaozhi_backend_py
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
cd ..
ollama pull qwen2.5:7b                  # 对话 / 流式对话模型（支持 Function Calling）
ollama pull andersc/qwen3-embedding:0.6b # 向量化模型（1024 维）

# 2. 一键启动（自动拉起 MySQL / MongoDB / Milvus 容器、建表、灌 RAG 索引、启动前后端）
./start-local.sh

# 3. 打开浏览器
open http://localhost:5173
```

`start-local.sh` 会自动完成：

| 步骤 | 说明 |
|------|------|
| 环境检查 | 校验 Python venv / Node / Ollama / Docker |
| 中间件 | 启动 `guigu-mysql`（3306）、`guigu-mongo`（27017）容器，并初始化 `appointment` 表 |
| 向量库 | 启动 Milvus standalone（19530）+ etcd + minio |
| 大模型 | 校验 Ollama 服务与所需模型是否就绪 |
| **后端（正式）** | `run.py`（FastAPI，自研 Harness）→ http://localhost:8081 |
| 前端 | `npm run dev` → http://localhost:5173（`/api` 代理指向 8081） |

停止所有服务：

```bash
./stop-local.sh
```

启动后的访问地址：

- 前端页面：<http://localhost:5173>
- 后端接口：<http://localhost:8081/xiaozhi/chat>
- 接口文档：<http://localhost:8081/docs>
- 链路追踪：<http://localhost:8081/trace>
- 运行指标：<http://localhost:8081/metrics>
- 日志目录：`logs/backend-py.log`、`logs/frontend.log`

> **Java 版已降级为遗留实现**（`guiguXiaozhi_backend/`，LangChain4j，8080），
> 保留用于 A/B 对比与回归参考。需要它时用 `./start-local.sh --java`（单跑）或
> `--with-java` / `--compare`（双跑）。

### Python 版后端（自研 Harness）★ 正式后端

> 方案原文见 `guiguXiaozhi_backend_py/PLAN.md`，实施状态与交接结论见根目录
> `改造进度与后续规划.md`。**方案是开工前文档，阈值与文件名以代码为准。**

**Python 版是当前的正式后端**；Java 版作为遗留实现保留。两者接口协议完全一致
（`/xiaozhi/chat` 返回 `text/stream;charset=utf-8` 裸文本分块），因此前端业务代码
零改动即可切换：

| | Java 版 | Python 版 |
|---|---|---|
| 目录 / 端口 | `guiguXiaozhi_backend/` · 8080 | `guiguXiaozhi_backend_py/` · 8081 |
| 框架 | Spring Boot + LangChain4j | FastAPI + 自研 Harness（不依赖 Agent 框架） |
| 记忆 | MongoDB 窗口 20 条 | MongoDB + 文件降级，token 预算裁剪 |
| 检索 | Milvus 纯向量 | Milvus **BM25 + 向量 RRF 混合检索**，内容哈希幂等灌库、别名原子切换 |
| 可观测 | 无链路追踪 | `/trace` span 树、`/metrics`、`/audit` 脱敏审计、响应头 `X-Trace-Id` |
| 可靠性 | 空响应重试 | 空响应重试、模型/工具级熔断降级、请求时间预算、限流、优雅停机、幻觉与越权门控 |

#### 启动

```bash
# 默认就是 Python 版 + 前端（/api 代理指向 8081）
./start-local.sh

# 方式二：双后端并存 + 自动生成 A/B 对比报告
./start-local.sh --compare

# 方式三：手动启动（需 Ollama / Milvus / MySQL / MongoDB 已在线）
cd guiguXiaozhi_backend_py
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
cp .env.example .env          # 可选；默认值即可直接运行
./.venv/bin/python run.py --port 8081
```

> **前端切换原理**：`guiguXiaozhi_frontend/vite.config.js` 的 `/api` 代理读取
> `VITE_API_TARGET`（默认 `http://localhost:8081`，即 Python 版）。
> `--java` 模式会注入 `VITE_API_TARGET=http://localhost:8080`，
> `ChatWindow.vue` 一行都不用改。
> Vite 只在启动时读配置，切换端口需重启前端 dev server。

#### Python 版专属端点

| 路径 | 说明 |
|---|---|
| `GET /health` | 存活探针（停机状态、在途请求数） |
| `GET /ready` | 就绪探针：逐项探测 Ollama / Milvus / MySQL，单探针 2s 超时 |
| `GET /metrics` | QPS、P50/P95、工具成功率、重试率、降级次数、熔断器与限流状态 |
| `GET /audit?limit=50` | 权限决策与工具执行审计（JSONL 落盘，身份证 / 密钥脱敏） |
| `GET /traces` · `GET /trace/{id}` | 追踪列表 / 单次对话的 span 树 JSON |
| `GET /trace` | **追踪可视化页面**（纯 HTML + 原生 JS，无需前端框架） |
| `GET /tools` | 当前注册的工具与参数 schema |
| `GET /docs` | FastAPI 自动生成接口文档 |

任意一次对话都能用响应头里的 `X-Trace-Id` 在 `/trace/{id}` 回查完整步骤树
（`http.request` → `memory.load` → `retrieval.search` → `context.assemble` →
`llm.chat` → `tool.execute` → `memory.write`）。

#### 形态 A 一键演示（内网 / 教学演示收口）

当前主线处于 **B0–B8 生产化批次完成后的形态 A 阶段性冻结**（基线 `183df96`，全量回归
`1123 passed / 6 skipped`），不引入 LangChain / LangGraph，也不继续为重构而重构。
号源由本地 HIS 替身（`local_his`）或 `mock` 提供，**不是医院真实号源**。

后端启动后（开启 `AUTH_ENABLED=true` / `APPROVAL_ENABLED=true` 时可演示完整审批闭环）：

```bash
cd guiguXiaozhi_backend_py
./.venv/bin/python scripts/demo_form_a.py                 # 完整演示：问候/急症分流/RAG/查号源/预约审批/越权403/取消审批
./.venv/bin/python scripts/demo_form_a.py --quick          # 秒级模式：只跑 0 次模型调用的确定性场景
./.venv/bin/python scripts/demo_form_a.py --base-url http://127.0.0.1:8099
```

脚本会核对 MySQL 真实落库状态、`tool_executions` 执行终态与 trace span 树，生成
`logs/demo-form-a-report.json` 与 `.md` 报告。配套剧本与讲解要点见
[`docs/形态A-演示剧本与交付说明.md`](docs/形态A-演示剧本与交付说明.md)，冻结边界与
形态 B/C 未启动原因见 [`docs/主体Agent整改-阶段性冻结与形态决策.md`](docs/主体Agent整改-阶段性冻结与形态决策.md)。

#### 测试、评估与 A/B 对比

```bash
cd guiguXiaozhi_backend_py
./.venv/bin/python -m pytest tests/ -q                # 离线单测（默认跳过集成测试）
./.venv/bin/python scripts/eval_rag.py                # RAG 召回率评估
./.venv/bin/python scripts/compare.py --help          # Java vs Python A/B 对比
./.venv/bin/python scripts/e2e_appointment.py --help  # 挂号 → MySQL → 取消全链路

# 真实依赖集成测试（需指定一套已启动的新版后端）
XIAOZHI_PY_BASE_URL=http://127.0.0.1:8082 \
  ./.venv/bin/python -m pytest tests/integration -q --run-integration
```

A/B 对比对同一批问题双发两套后端，产出 Markdown + JSON 报告（回答文本、耗时、
Python 侧 span 数、工具调用与检索命中）：

```bash
./.venv/bin/python scripts/compare.py \
  --java http://localhost:8080 --python http://localhost:8081 \
  --questions-file tests/eval/ab_questions.txt --timeout 180 \
  --output logs/ab-report.md --json logs/ab-report.json
```

#### 容器化

`guiguXiaozhi_backend_py/` 下提供 `Dockerfile` 与 `compose.yaml`，复用宿主机的
MySQL / MongoDB / Milvus / Ollama（`host.docker.internal`），不需要在容器里再拉一套中间件。

---

### 本地化改造说明

| 原云端依赖 | 本地替代方案 | 涉及文件 |
|-----------|-------------|---------|
| 阿里云百炼 `qwen-max` / `qwen-plus` | Ollama `qwen2.5:7b` | `config/OllamaConfig.java` |
| 阿里云百炼 `text-embedding-v3` | Ollama `andersc/qwen3-embedding:0.6b` | `config/OllamaConfig.java` |
| Pinecone 云端向量库 | **本地 Docker Milvus**（standalone），知识库启动时自动切分向量化入库，索引持久化 | `config/EmbeddingStoreConfig.java` |
| `DASH_SCOPE_API_KEY` / `PINECONE_API_KEY` | 不再需要 | `application.properties` |

### 哪些是真实调用、哪些是 Mock

原则：**本地能正常调通的一律真调；只有调不通的外部接口才用 Mock，并留好替换成真实接口的口子。**

| 能力 | 当前实现 | 是否 Mock | 说明 |
|------|---------|----------|------|
| 对话 / 流式对话 / 向量化 | 本机 Ollama | ❌ 真实调用 | 本地推理，无外部依赖 |
| 向量库（RAG 检索） | 本地 Docker Milvus | ❌ 真实调用 | 索引持久化，重启不用重新向量化 |
| 业务数据（预约记录） | 本地 Docker MySQL | ❌ 真实调用 | MyBatis-Plus 直接读写 |
| 对话记忆 | 本地 Docker MongoDB | ❌ 真实调用 | LangChain4j `ChatMemoryStore` 持久化 |
| **专家名录**（哪位医生擅长什么） | **检索本地向量库（Milvus）** | ❌ **真实调用** | `VectorStoreDoctorService`，从知识库 `doctors.md` 检索解析 |
| **号源 / 排班查询** | `MockSlotService` | ✅ **Mock** | 真实环境要调医院 HIS / 统一挂号平台，本地调不通，用本地内存模拟排班规则 |

Mock 的部分只有 `SlotService` 一个，替换成真实接口只需两步，工具层代码不用动：

```java
// 1) 新建 HisSlotService implements SlotService，在方法里调用医院挂号平台接口
// 2) 在 MedicalServiceConfig 里把 MockSlotService 换成你的实现
@Bean
public SlotService slotService(DoctorService doctorService) {
    return new MockSlotService(doctorService);   // ← 改成 new HisSlotService(...)
}
```

`MockSlotService` 的排班规则是**确定性**的（同样入参永远同样结果），方便联调与回归：
周一至周五出诊（周末不出诊）、同科室医生轮流值上午/下午、每位医生每日 1~5 个号、
约 10% 概率当日已约满（用于覆盖"号源已满"分支）。

改造过程中踩到并已修复的几个坑（代码里都有注释说明原因）：

| # | 问题 | 原因 | 修复位置 |
|---|------|------|---------|
| 1 | 模型收到乱码，全是 `?`，且用英文作答 | LangChain4j 的 Ollama 模块默认依赖 Spring RestClient，其 `StringHttpMessageConverter` 用 ISO-8859-1 写请求体，中文全部被转成 `?` | `OllamaConfig#ollamaHttpClientBuilder` 统一改用 JDK `HttpClient`（UTF-8） |
| 2 | 被英文知识注入模板"带跑"，回答变英文 | LangChain4j 默认注入模板是英文的 `"Answer using the following information:..."` | `XiaozhiAgentConfig#retrievalAugmentorXiaozhi` 换成中文模板 |
| 3 | 偶尔返回空白回答 | 本地 Ollama 在提示词缓存命中 + 模型直接输出工具调用时，有小概率返回 HTTP 200 但内容为空的响应 | `XiaozhiController#chatWithRetry` 用 `switchIfEmpty` 自动重试；`RetryStreamingChatModel` 作为第二道保险 |
| 4 | 长对话被截断 | Ollama 默认上下文只有 4k，系统提示词 + 工具定义 + 知识库 + 20 条历史很容易超 | `OllamaConfig` 中 `numCtx` 调大到 8192 |
| 5 | 小模型不按流程调用"预约挂号"工具 | 工具入参是嵌套对象且带必填 `id`，小模型无法正确映射 | `AppointmentTools` 改成扁平字符串参数；`bookAppointment` 内部自动查号源 |

> **模型选择**：本地模型能力有限，工具调用的稳定性与模型参数量正相关。
> 脚本 `start-local.sh` 会自动挑选本机已安装的模型（优先 `qwen2.5:7b`，其次 `3b` / `1.5b`）；
> 如果配置的模型本机没装，`OllamaConfig` 也会自动回退到已安装的模型。

### ⌨️ 手动启动（不使用脚本）

<details>
<summary>展开查看</summary>

```bash
# 1) 中间件
docker run -d --name guigu-mysql -e MYSQL_ROOT_PASSWORD=123456 \
  -e MYSQL_DATABASE=guiguxiaozhi -p 3306:3306 mysql:8.0.35 \
  --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci
docker run -d --name guigu-mongo -p 27017:27017 mongo:7

# 建表
docker exec -i mysql mysql -uroot -p123456 <<'SQL'
USE guiguxiaozhi;
CREATE TABLE IF NOT EXISTS appointment (
    id          BIGINT AUTO_INCREMENT PRIMARY KEY COMMENT '主键',
    username    VARCHAR(64)  NOT NULL COMMENT '患者姓名',
    id_card     VARCHAR(32)  NOT NULL COMMENT '身份证号',
    department  VARCHAR(64)  NOT NULL COMMENT '预约科室',
    date        VARCHAR(16)  NOT NULL COMMENT '预约日期',
    time        VARCHAR(8)   NOT NULL COMMENT '时段：上午 / 下午',
    doctor_name VARCHAR(64)  DEFAULT NULL COMMENT '医生姓名'
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT ='预约挂号记录表';
SQL

# 2) 后端
cd guiguXiaozhi_backend && mvn spring-boot:run

# 3) 前端
cd guiguXiaozhi_frontend && npm install && npm run dev
```

</details>

### 云端部署方式（保留原方案）

<details>
<summary>展开查看</summary>

### 环境要求

| 依赖 | 版本 | 用途 |
|------|------|------|
| JDK | 17+ | 后端运行 |
| Maven | 3.6+ | 后端构建 |
| Node.js | 18+ / npm | 前端构建 |
| MySQL | 8.0 | 业务库（库名 `guiguxiaozhi`） |
| MongoDB | 6.0+ | 对话记忆库（库名 `chat_memory_db`） |
| Pinecone 账号 | — | 向量索引 `xiaozhi-index`（namespace: `xiaozhi-namespace`，AWS us-east-1） |
| 阿里云百炼账号 | — | 对话 / 流式 / Embedding 模型调用 |

### 1. 初始化 MySQL

在 MySQL 中执行：

```sql
CREATE DATABASE IF NOT EXISTS guiguxiaozhi DEFAULT CHARACTER SET utf8mb4;
USE guiguxiaozhi;

CREATE TABLE IF NOT EXISTS appointment (
    id          BIGINT AUTO_INCREMENT PRIMARY KEY COMMENT '主键',
    username    VARCHAR(64)  NOT NULL COMMENT '患者姓名',
    id_card     VARCHAR(32)  NOT NULL COMMENT '身份证号',
    department  VARCHAR(64)  NOT NULL COMMENT '预约科室',
    date        VARCHAR(16)  NOT NULL COMMENT '预约日期，如 2025-04-14',
    time        VARCHAR(8)   NOT NULL COMMENT '时段：上午 / 下午',
    doctor_name VARCHAR(64)  DEFAULT NULL COMMENT '医生姓名'
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT ='预约挂号记录表';
```

如需修改数据库连接，编辑 `guiguXiaozhi_backend/src/main/resources/application.properties` 中的 `spring.datasource.*` 配置。

### 2. 配置环境变量

| 环境变量 | 用途 |
|----------|------|
| `DASH_SCOPE_API_KEY` | 阿里云百炼 API Key（对话模型、流式模型、Embedding 共用） |
| `PINECONE_API_KEY` | Pinecone 向量数据库 API Key |

> 也可以在 `application.properties` 中直接填入密钥（注意勿提交到公开仓库）。

### 3. 初始化知识库（RAG）

1. 准备医院知识文档（Markdown / PDF 均可，项目已引入 PDFBox 解析器）
2. 打开测试类 `EmbeddingTest`，将 `testUploadKnowledgeLibrary()` 中的文档路径替换为你的知识库文件路径（如 `医院信息.md`、`科室信息.md`、`神经内科.md`）
3. 运行该测试方法：文档将被切分、向量化并写入 Pinecone 索引

### 4. 启动后端

```bash
cd guiguXiaozhi_backend
mvn spring-boot:run
```

服务启动于 `http://localhost:8080`。

### 5. 启动前端

```bash
cd guiguXiaozhi_frontend
npm install
npm run dev
```

访问 `http://localhost:5173` 即可开始与小智对话。Vite 已将 `/api` 请求代理至后端 `8080` 端口。

</details>

---

## 核心机制解析

### RAG 检索增强生成

- 医院信息、科室介绍等知识文档经 `text-embedding-v3` 向量化后存入 **Pinecone**
- 每次对话由 `EmbeddingStoreContentRetriever` 检索相关知识片段（**Top-1，相似度 ≥ 0.8**）注入大模型上下文，提升回答的专业性与准确性
- 相关配置：`EmbeddingStoreConfig`（向量存储）、`XiaozhiAgentConfig`（ContentRetriever）

### Function Calling 工具调用

大模型通过 LangChain4j 的 `@Tool` 注解自动识别调用意图，将自然语言映射为数据库操作（`AppointmentTools`）：

| 工具 | 行为 |
|------|------|
| `queryDepartment` | 按科室 / 日期 / 时段 / 医生查询号源（当前为演示桩实现） |
| `bookAppointment` | 预约挂号：先查重（同科室 + 时段已有预约则拦截），再写入预约记录 |
| `cancelAppointment` | 取消预约：查询记录存在则删除，否则提示无预约记录 |

System Prompt 中约定了严格的执行规则：**预约前必须确认患者姓名、身份证号、科室、日期、时段**（医生可选），信息不全时主动向用户追问，杜绝"信息不全直接下单"。

### 流式输出

- 后端 `POST /xiaozhi/chat` 返回 `Flux<String>`（`produces = "text/stream;charset=utf-8"`），基于 LangChain4j Reactor 适配器逐 token 下发
- 前端通过 axios `onDownloadProgress` 增量读取响应体并实时渲染，实现类 ChatGPT 的打字机效果，显著改善等待体验

### 对话记忆（MongoDB 持久化）

- `MongoChatMemoryStore` 实现 LangChain4j 的 `ChatMemoryStore` 接口，将对话消息序列化为 JSON 存入 MongoDB 的 `chat_messages` 集合
- `MessageWindowChatMemory` 按 `memoryId` 隔离，每会话保留最近 20 条消息（滑动窗口）
- 前端在浏览器 `localStorage` 中保存会话标识，刷新页面后对话上下文依然连续

---

## API 文档

后端集成 Knife4j（OpenAPI 3），启动后访问：

- **Knife4j UI**: `http://localhost:8080/doc.html`
- **OpenAPI JSON**: `http://localhost:8080/v3/api-docs`

核心接口：

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/xiaozhi/chat` | 对话接口，`{ "memoryId": 123, "message": "..." }`，返回流式文本 |

两套后端的 `/xiaozhi/chat` 请求/响应格式一致（Java 版 `memoryId` 为 `Long`，Python 版会
自动 `str()` 转换）。Python 版额外提供 `/health`、`/ready`、`/metrics`、`/audit`、
`/traces`、`/trace`、`/tools`、`/docs`，见上文「Python 版专属端点」。

---

## 测试

后端内置多组单元测试（`src/test/java`），覆盖 AI 链路各环节：

| 测试类 | 覆盖内容 |
|--------|----------|
| `LLMTest` | 大模型基础对话 |
| `EmbeddingTest` | 向量化 / Pinecone 存取 / 知识库上传 |
| `RAGTest` | 知识检索 |
| `ToolsTest` | 工具调用 |
| `ChatMemoryTest` / `MongoCrudTest` | 记忆持久化与 MongoDB CRUD |
| `PromptTest` | 提示词模板 |
| `AIServiceTest` | AI Service 装配 |
| `AppointmentServiceTest` | 预约业务逻辑 |

Python 版另有一套独立测试（**全部离线可跑**，不依赖 Ollama / Milvus / MySQL / MongoDB）：

| 命令 | 覆盖内容 |
|---|---|
| `pytest tests/ -q` | 单测：RAG 分块与检索、质量门控、重试/熔断、指标/审计/生命周期、日志与护栏、engine 可靠性、trace 时长统计 |
| `pytest tests/integration -q --run-integration` | 集成测试：打真实服务的健康/就绪探针、工具注册表、一次真实对话与追踪树（默认跳过，需 `XIAOZHI_PY_BASE_URL`） |
| `python scripts/eval_rag.py` | RAG 召回率评估（`tests/eval/rag_eval.json`） |
| `python scripts/e2e_appointment.py` | 端到端：问诊 → 分导诊 → 挂号 → MySQL 落库 → 取消 |

---

## 项目亮点

- **全链路 AI 能力整合**：RAG + Function Calling + 流式输出 + 多轮记忆，一个项目覆盖 LangChain4j 核心特性
- **多模型兼容设计**：同时支持阿里云 Qwen、DeepSeek-V3（百炼兼容模式）与本地 Ollama，可灵活切换
- **业务与 AI 深度融合**：自然语言直接驱动数据库 CRUD，无需额外中间层
- **生产级持久化方案**：MongoDB 存对话历史、MySQL 存业务数据，职责清晰
- **严格的提示词工程**：System Prompt 明确角色定位、回答格式与边界规则，有效减少幻觉与越权行为

---

## Roadmap

- [ ] 接入医生排班系统，实现真实号源查询与候诊队列管理
- [ ] 支持图片输入（多模态），辅助皮肤科等科室远程初步诊断
- [ ] 引入用户认证，关联患者历史就诊记录，实现个性化问诊
- [ ] 对接医院 HIS 系统，打通检查报告、处方等完整就医数据链路
- [ ] 微服务化改造，支持高并发场景下的水平扩展

---

## 免责声明

本项目为 AI 技术演示与教学项目。AI 生成内容仅供参考，**不构成医疗诊断依据**。如遇健康问题，请及时前往正规医疗机构就诊。

---

# English Version

## Table of Contents

- [Project Overview](#project-overview)
- [Key Features](#key-features)
- [Technical Architecture](#technical-architecture)
- [Project Structure](#project-structure)
- [Quick Start](#quick-start)
- [Python Backend (In-house Harness)](#python-backend-in-house-harness)
- [Core Mechanisms](#core-mechanisms)
- [API Documentation](#api-documentation)
- [Tests](#tests)
- [Highlights](#highlights)
- [Roadmap](#roadmap-1)
- [Disclaimer](#disclaimer)

---

## Project Overview

**Guigu Xiaozhi** is an intelligent AI medical companion assistant built on the [LangChain4j](https://github.com/langchain4j/langchain4j) framework, designed for Peking Union Medical College Hospital. Instead of navigating complex hospital procedures, patients simply describe their symptoms and needs in conversation, and Xiaozhi handles the rest:

- **AI Medical Consultation** — evidence-based cause analysis, treatment suggestions and guidance on when to seek care
- **Smart Department Triage** — recommends the most suitable department based on symptoms
- **Appointment Booking** — queries availability, confirms details, and completes or cancels bookings through conversation

The project fully integrates Large Language Models (LLM), Retrieval-Augmented Generation (RAG), Function Calling, streaming output and multi-turn chat memory — an end-to-end showcase of LangChain4j's core features. A single conversation covers the complete journey from consultation and triage to appointment booking, with no manual database operations required.

> This is a hands-on AI application project. Some parts, such as slot querying, are demo implementations (see [Roadmap](#roadmap-1)). It serves as a reference implementation for a LangChain4j + Spring Boot + Vue full-stack AI application.

---

## Key Features

### 🩺 AI Medical Consultation

As a professionally trained medical advisor, Xiaozhi provides, based on current clinical practice and research:

- Cause analysis and diagnostic direction suggestions
- Treatment plans and preventive measures (including drug names, dosages, and treatment courses)
- Guidance on when to seek medical care, clearly indicating whether further examinations or an in-person visit are needed

### 🧭 Smart Department Triage

Based on the patient's symptoms and medical needs, Xiaozhi intelligently recommends the most suitable department, helping patients find the right entry point quickly and reducing unnecessary back-and-forth between departments.

### 📅 Smart Appointment Booking

The full booking flow can be completed through natural language:

1. Real-time query of available slots for a target department, date, and time period (morning / afternoon)
2. Automatic collection of required details — name, ID card number, department, date, time period, and optionally a doctor — and the booking is **only executed after the user confirms all information**
3. Duplicate booking prevention: an existing booking for the same department and time period is detected and blocked with a clear notice

### ❌ Appointment Cancellation

Appointments can be cancelled through conversation: the system queries and deletes the matching record automatically, with no manual intervention required.

### 💬 Multi-turn Dialogue & Memory Management

- Chat memory is persisted in MongoDB, keeping conversations coherent within a session
- Each session window keeps up to **20 recent messages**
- Memory is isolated per user (`memoryId`), keeping conversations private and personalized

---

## Technical Architecture

### Architecture Overview

```mermaid
flowchart LR
    subgraph FE["Frontend · Vue 3 + Element Plus"]
        UI["ChatWindow.vue<br/>Chat UI · Streaming render"]
    end

    subgraph BE["Backend · Spring Boot 3.2 + WebFlux"]
        CTRL["XiaozhiController<br/>POST /xiaozhi/chat"]
        AGENT["XiaozhiAgent · @AiService<br/>System Prompt + Tools + RAG + Memory"]
        TOOLS["AppointmentTools<br/>Book / Cancel / Query slots"]
        RET["ContentRetriever<br/>Top-1, score ≥ 0.8"]
        MEM["ChatMemoryProvider<br/>Window of 20 messages"]
    end

    subgraph STORE["Storage Layer"]
        MYSQL[("MySQL<br/>Appointments")]
        MONGO[("MongoDB<br/>Chat history")]
        PINE[("Pinecone<br/>Hospital knowledge vectors")]
    end

    subgraph LLM["Model Layer · Swappable"]
        QWEN["DashScope Qwen<br/>qwen-max / qwen-plus(streaming)"]
        DS["DeepSeek-V3<br/>DashScope compatible mode"]
        OL["Ollama local<br/>deepseek-r1:1.5b"]
    end

    UI -->|"HTTP stream text/stream"| CTRL
    CTRL -->|"Flux&lt;String&gt;"| AGENT
    AGENT --> TOOLS
    AGENT --> RET
    AGENT --> MEM
    TOOLS --> MYSQL
    MEM --> MONGO
    RET --> PINE
    AGENT -->|"Streaming chat"| QWEN
    AGENT -.-> DS
    AGENT -.-> OL
```

### Technology Stack

| Layer | Technology | Notes |
|-------|------------|-------|
| Frontend | Vue 3.5 + Element Plus 2.8 + Vite 5 | Chat UI, incremental HTTP stream rendering, local session identity |
| Backend | Spring Boot 3.2.6 + WebFlux | RESTful API, `Flux<String>` streaming responses |
| AI Framework | LangChain4j 1.0.0-beta3 | AI Service, @Tool calling, RAG, ChatMemory |
| LLM | Alibaba Cloud DashScope Qwen (qwen-max / qwen-plus) | Streaming chat, text embeddings (text-embedding-v3) |
| Compatible model | DeepSeek-V3 (DashScope compatible mode) | Connected via the OpenAI-compatible endpoint |
| Local model | Ollama (deepseek-r1:1.5b) | Optional local inference for offline scenarios |
| Vector DB | Pinecone (AWS us-east-1) | Hospital knowledge base vectors, RAG retrieval |
| Session storage | MongoDB | Persistent chat history, per-user isolation |
| Business DB | MySQL + MyBatis-Plus 3.5.11 | Appointment record CRUD |
| API docs | Knife4j 4.3.0 (OpenAPI 3) | Online API testing and documentation |

### A Complete Conversation Flow

Using "booking" as an example:

```mermaid
sequenceDiagram
    participant U as User
    participant F as Frontend ChatWindow.vue
    participant B as Backend XiaozhiController
    participant A as XiaozhiAgent
    participant P as Pinecone KB
    participant M as MongoDB Memory
    participant T as AppointmentTools
    participant DB as MySQL Appointments

    U->>F: Describes symptoms, asks which department
    F->>B: POST /xiaozhi/chat {memoryId, message}
    B->>A: Streaming call to AI Service
    A->>P: RAG retrieval of department knowledge
    A->>M: Load chat history for this memoryId
    A-->>F: Stream triage advice back
    U->>F: "Book cardiology, Dr. Zhang, Apr 14 morning"
    F->>B: POST /xiaozhi/chat
    B->>A: Recognize booking intent
    A->>T: queryDepartment checks availability
    A-->>F: Confirm booking details with the user
    U->>F: "Confirm booking"
    A->>T: bookAppointment (duplicate check)
    T->>DB: Insert appointment record
    A-->>F: Return booking details
```

---

## Project Structure

```
guiguXiaozhi/
├── guiguXiaozhi_backend/                    # Backend service (Spring Boot 3.2)
│   ├── pom.xml                              # Maven dependencies (Spring Boot / LangChain4j BOM)
│   └── src/
│       ├── main/java/com/atguigu/java/ai/langchain4j/
│       │   ├── XiaozhiApp.java              # Application entry
│       │   ├── assistant/                   # AI Service interface definitions
│       │   │   ├── XiaozhiAgent.java        # ★ Main agent (streaming + tools + RAG + memory)
│       │   │   ├── MemoryChatAssistant.java # Memory feature example
│       │   │   └── SeparateChatAssistant.java # Per-user isolation example
│       │   ├── config/                      # Bean wiring
│       │   │   ├── XiaozhiAgentConfig.java  # ChatMemoryProvider + RAG ContentRetriever
│       │   │   └── EmbeddingStoreConfig.java# Pinecone embedding store
│       │   ├── controller/XiaozhiController.java  # POST /xiaozhi/chat
│       │   ├── tools/                       # Function Calling tools
│       │   │   ├── AppointmentTools.java    # ★ Book / cancel / query slots
│       │   │   └── CalculatorTools.java     # Calculator example
│       │   ├── store/MongoChatMemoryStore.java  # ★ MongoDB memory persistence
│       │   ├── entity/ mapper/ service/     # Booking business layer (MyBatis-Plus)
│       │   └── bean/                        # ChatForm / ChatMessages
│       └── main/resources/
│           ├── application.properties       # Model / DB / vector store config
│           ├── xhaozhi-prompt-template.txt  # ★ System Prompt (role & rules)
│           └── mapper/AppointmentMapper.xml
└── guiguXiaozhi_frontend/                   # Frontend (Vue 3 + Vite)
    └── src/
        ├── App.vue                          # App entry
        ├── components/ChatWindow.vue        # ★ Core chat component (streaming render / session)
        └── main.js                          # Element Plus registration
```

---

## Quick Start

### Requirements

| Dependency | Version | Purpose |
|------------|---------|---------|
| JDK | 17+ | Backend runtime |
| Maven | 3.6+ | Backend build |
| Node.js | 18+ / npm | Frontend build |
| MySQL | 8.0 | Business DB (database `guiguxiaozhi`) |
| MongoDB | 6.0+ | Chat memory DB (database `chat_memory_db`) |
| Pinecone account | — | Vector index `xiaozhi-index` (namespace: `xiaozhi-namespace`, AWS us-east-1) |
| Alibaba DashScope account | — | Chat / streaming / embedding model calls |

### 1. Initialize MySQL

Run in MySQL:

```sql
CREATE DATABASE IF NOT EXISTS guiguxiaozhi DEFAULT CHARACTER SET utf8mb4;
USE guiguxiaozhi;

CREATE TABLE IF NOT EXISTS appointment (
    id          BIGINT AUTO_INCREMENT PRIMARY KEY COMMENT 'Primary key',
    username    VARCHAR(64)  NOT NULL COMMENT 'Patient name',
    id_card     VARCHAR(32)  NOT NULL COMMENT 'ID card number',
    department  VARCHAR(64)  NOT NULL COMMENT 'Department',
    date        VARCHAR(16)  NOT NULL COMMENT 'Appointment date, e.g. 2025-04-14',
    time        VARCHAR(8)   NOT NULL COMMENT 'Period: morning / afternoon',
    doctor_name VARCHAR(64)  DEFAULT NULL COMMENT 'Doctor name'
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT ='Appointment records';
```

To change the database connection, edit `spring.datasource.*` in `guiguXiaozhi_backend/src/main/resources/application.properties`.

### 2. Configure Environment Variables

| Variable | Purpose |
|----------|---------|
| `DASH_SCOPE_API_KEY` | Alibaba DashScope API Key (shared by chat, streaming and embedding models) |
| `PINECONE_API_KEY` | Pinecone API Key |

> You may also hardcode the keys in `application.properties` (make sure not to commit them to a public repo).

### 3. Initialize the Knowledge Base (RAG)

1. Prepare hospital knowledge documents (Markdown or PDF — the PDFBox parser is already included)
2. Open `EmbeddingTest` and replace the document paths in `testUploadKnowledgeLibrary()` with your own (e.g. `hospital-info.md`, `departments.md`, `neurology.md`)
3. Run the test method: documents are split, embedded, and written into the Pinecone index

### 4. Start the Backend

```bash
cd guiguXiaozhi_backend
mvn spring-boot:run
```

The service runs at `http://localhost:8080`.

### 5. Start the Frontend

```bash
cd guiguXiaozhi_frontend
npm install
npm run dev
```

Open `http://localhost:5173` and start chatting with Xiaozhi. Vite proxies `/api` requests to the backend on port `8080`.

---

## Python Backend (In-house Harness)

The repository ships a **second, independently runnable backend** written in Python
(FastAPI + an in-house Harness, no Agent framework). It speaks exactly the same wire
protocol as the Java backend — `POST /xiaozhi/chat` returns a raw
`text/stream;charset=utf-8` chunked stream — so the Vue frontend needs no changes.

| | Java | Python |
|---|---|---|
| Path / port | `guiguXiaozhi_backend/` · 8080 | `guiguXiaozhi_backend_py/` · 8081 |
| Framework | Spring Boot + LangChain4j | FastAPI + in-house Harness |
| Retrieval | Milvus dense vectors | Milvus **BM25 + dense RRF hybrid**, idempotent ingestion, atomic alias switch |
| Observability | none | `/trace` span tree, `/metrics`, redacted `/audit`, `X-Trace-Id` header |
| Resilience | empty-response retry | retry, model/tool circuit breakers, time budget, rate limit, graceful shutdown, quality gates |

### Start

```bash
./start-local.sh --python      # Python backend only; Vite /api proxy -> 8081
./start-local.sh --compare     # both backends + auto A/B report

cd guiguXiaozhi_backend_py
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
./.venv/bin/python run.py --port 8081
```

`vite.config.js` reads `VITE_API_TARGET` (default `http://localhost:8080`);
`--python` sets it to `http://localhost:8081`. Restart Vite when switching targets.

### Extra endpoints & tooling

| Path | Purpose |
|---|---|
| `GET /health` · `GET /ready` | liveness / readiness probes (2s per-probe timeout) |
| `GET /metrics` · `GET /audit` | QPS, P50/P95, tool success rate; redacted JSONL audit |
| `GET /traces` · `GET /trace/{id}` · `GET /trace` | trace list, span-tree JSON, visual trace page |
| `GET /tools` · `GET /docs` | registered tool schemas; FastAPI docs |

```bash
cd guiguXiaozhi_backend_py
./.venv/bin/python -m pytest tests/ -q
./.venv/bin/python scripts/compare.py --questions-file tests/eval/ab_questions.txt --timeout 180
./.venv/bin/python scripts/e2e_appointment.py --help
XIAOZHI_PY_BASE_URL=http://127.0.0.1:8082 \
  ./.venv/bin/python -m pytest tests/integration -q --run-integration
```

Design and implementation status: `guiguXiaozhi_backend_py/PLAN.md` and
`改造进度与后续规划.md` (Chinese). PLAN is a pre-implementation design — thresholds
and filenames in code take precedence. Integration tests are skipped by default.

---

## Core Mechanisms

### RAG (Retrieval-Augmented Generation)

- Hospital information and department introductions are embedded with `text-embedding-v3` and stored in **Pinecone**
- On each turn, `EmbeddingStoreContentRetriever` retrieves the most relevant segment (**Top-1, similarity ≥ 0.8**) and injects it into the LLM context, improving the professionalism and accuracy of answers
- Relevant configs: `EmbeddingStoreConfig` (embedding store), `XiaozhiAgentConfig` (ContentRetriever)

### Function Calling (Tool Invocation)

The LLM recognizes intents through LangChain4j's `@Tool` annotation and maps natural language to database operations (`AppointmentTools`):

| Tool | Behavior |
|------|----------|
| `queryDepartment` | Queries slot availability by department / date / period / doctor (currently a demo stub) |
| `bookAppointment` | Books an appointment: checks for duplicates first (same department + period blocks), then inserts the record |
| `cancelAppointment` | Cancels an appointment: deletes the record if it exists, otherwise informs the user no record was found |

The System Prompt enforces strict rules: **the user's name, ID card number, department, date and period must be confirmed before booking** (doctor optional). If information is incomplete, Xiaozhi proactively asks for it — no "book with missing info".

### Streaming Output

- The backend `POST /xiaozhi/chat` returns `Flux<String>` (`produces = "text/stream;charset=utf-8"`), streaming token-by-token via the LangChain4j Reactor adapter
- The frontend reads the response incrementally with axios `onDownloadProgress` and renders in real time — a ChatGPT-style typewriter effect that dramatically improves the waiting experience

### Chat Memory (MongoDB Persistence)

- `MongoChatMemoryStore` implements LangChain4j's `ChatMemoryStore`, serializing messages to JSON and storing them in the `chat_messages` collection
- `MessageWindowChatMemory` isolates memory by `memoryId`, keeping the most recent 20 messages per session (sliding window)
- The frontend persists the session identifier in browser `localStorage`, so conversation context survives page refreshes

---

## API Documentation

Knife4j (OpenAPI 3) is integrated. After startup, visit:

- **Knife4j UI**: `http://localhost:8080/doc.html`
- **OpenAPI JSON**: `http://localhost:8080/v3/api-docs`

Core endpoint:

| Method | Path | Description |
|--------|------|-------------|
| POST | `/xiaozhi/chat` | Chat endpoint, body `{ "memoryId": 123, "message": "..." }`, returns a text stream |

---

## Tests

The backend ships a set of unit tests (`src/test/java`) covering every stage of the AI pipeline:

| Test class | Coverage |
|------------|----------|
| `LLMTest` | Basic LLM chat |
| `EmbeddingTest` | Embedding / Pinecone storage / knowledge base upload |
| `RAGTest` | Knowledge retrieval |
| `ToolsTest` | Tool invocation |
| `ChatMemoryTest` / `MongoCrudTest` | Memory persistence and MongoDB CRUD |
| `PromptTest` | Prompt templates |
| `AIServiceTest` | AI Service wiring |
| `AppointmentServiceTest` | Booking business logic |

---

## Highlights

- **Full-stack AI integration**: RAG + Function Calling + streaming output + multi-turn memory — one project covering LangChain4j's core features
- **Multi-model support**: Alibaba Cloud Qwen, DeepSeek-V3 (DashScope compatible mode) and local Ollama are all supported and switchable
- **Deep business-AI integration**: natural language directly drives database CRUD with no extra middle layer
- **Production-grade persistence**: MongoDB for chat history, MySQL for business data — clear separation of concerns
- **Strict prompt engineering**: the System Prompt defines role, response format and boundary rules, effectively reducing hallucinations and out-of-scope behavior

---

## Roadmap

- [ ] Integrate a real doctor scheduling system for live slot queries and waiting queue management
- [ ] Support image input (multimodal) for remote preliminary diagnosis in departments like dermatology
- [ ] Introduce user authentication and link patients' historical visit records for personalized consultations
- [ ] Connect to the hospital HIS system to complete the data chain of reports, prescriptions, etc.
- [ ] Refactor into microservices for horizontal scaling under high concurrency

---

## Disclaimer

This is an AI technology demo and educational project. AI-generated content is for reference only and **does not constitute a medical diagnosis**. If you have health concerns, please visit a qualified medical institution in time.

---

*Last Updated: 2026.11.10*
