"""配置管理 —— 对齐参考项目 mini_harness/utils/config.py 的单例模式。

配置优先级：环境变量 > .env 文件 > 默认值。
所有密钥与连接信息都从这里出，不散落在代码里。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import List, Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """全局配置"""

    model_config = SettingsConfigDict(
        env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # ---------- 运行环境 ----------
    # development（默认）：本地开发 / 内网演示，沿用宽松默认值；
    # production：启动时执行 config_guard 的 fail-fast 校验，不合规直接拒绝启动。
    # 注意：production 是一个**门禁**而非"更快的配置"，当前仓库没有真实 HIS 适配器，
    # 因此该模式下必然启动失败（这是刻意的，见 config_guard.py）。
    app_env: str = "development"
    # 号源适配器选择（组合根据此装配）：
    #   mock       = 无 HIS 时的纯离线兜底（默认；**不是院方数据源**）
    #   local_his  = 本地高保真 HIS 替身（推荐演示/联调，HIS 自持主档）
    #   his        = 真实医院 HIS 网关
    # 后两者下，科室字典/医生名录/号源/预约/退号/查单**全部只读 HIS**。
    slot_service_impl: str = "mock"
    # ---- Phase 3b：真实 HIS 对接配置（slot_service_impl=his 时必填）----
    # 网关地址（HIS 暴露的 REST 网关，不是数据库直连）
    his_api_base_url: str = ""
    # 认证 token（Sa-Token 等，由医院侧签发；**不进代码库**，走环境注入）
    his_api_token: str = ""
    # 单次调用超时（秒）—— 超时会被归类为"结果不确定"→ UNKNOWN
    his_api_timeout: float = 10.0
    # ---- HIS 边界韧性（超时 / 网络波动 / 报错）----
    # 总尝试次数（含首次）。写操作只有带幂等键时才会重试（= 同键重放查证）
    his_max_attempts: int = 2
    # 院方 HIS 若未实现幂等，必须设为 false：否则超时重试会重复扣号源
    his_retry_writes: bool = True
    # 连续基础设施失败达阈值 → 熔断快速失败，避免请求堆满线程池
    his_breaker_threshold: int = 5
    his_breaker_recovery_seconds: float = 20.0
    # 响应体上限（字节）：故障 HIS 可能吐回整页 HTML 或无限流
    his_max_response_bytes: int = 1 << 20
    # 医院机构号（orgId）
    his_org_id: str = ""
    # ---- 院方端点映射：接真实 HIS 时**只改这里**（空 = 用参考项目默认路径）----
    # 全部 HIS 端点集中配置，避免散落在业务代码里；见 his_client._paths。
    his_slots_path: str = ""       # 号源查询 GET
    his_slot_path: str = ""        # 号表实例前缀（拼 /{id}）
    his_hold_path: str = ""        # 预占 POST
    his_confirm_path: str = ""     # 落单 POST
    his_release_path: str = ""     # 释放预占 POST
    his_cancel_path: str = ""      # 退号 POST
    his_booking_path: str = ""     # 查单前缀（拼 /{id}）
    his_by_key_path: str = ""      # 按幂等键查单前缀
    his_bookings_path: str = ""    # 挂号单列表 GET
    his_patient_path: str = ""     # 患者建档 POST
    his_patients_path: str = ""    # 患者主档查询 GET
    his_depts_path: str = ""       # 科室字典 GET
    his_dept_path: str = ""        # 科室详情前缀（拼 /{id}）
    his_doctors_path: str = ""     # 医生名录 GET
    # 患者引用脱敏盐（P0-06：业务主键逐步切到 patient_ref，盐必须由环境注入）
    his_patient_ref_salt: str = ""
    # ---- 本地 HIS 替身（slot_service_impl=local_his 时生效）----
    # 每人每天的限号数（号源池大小）
    local_his_limit_num: int = 5
    # 状态持久化文件（留空 = 只在内存中，重启丢失号源状态）
    local_his_state_path: str = ""

    # ---------- 服务 ----------
    host: str = "127.0.0.1"
    port: int = 8081  # 与 Java 版（8080）并存，便于 A/B 对比

    # ---------- 模型（Ollama） ----------
    ollama_base_url: str = "http://localhost:11434"
    ollama_chat_model: str = "qwen2.5:7b"
    ollama_embedding_model: str = "andersc/qwen3-embedding:0.6b"
    ollama_temperature: float = 0.1  # 小模型工具调用稳定性
    ollama_num_ctx: int = 8192
    ollama_timeout: float = 300.0
    ollama_max_retries: int = 2  # 空响应重试次数

    # ---------- 向量库（Milvus） ----------
    milvus_uri: str = "http://localhost:19530"
    # pymilvus 客户端级超时（秒）：默认 None 会触发长重试，Milvus 挂掉时阻塞数分钟
    milvus_timeout_seconds: float = 2.0
    milvus_alias: str = "xiaozhi_knowledge_py"  # 与 Java 版分开，便于 A/B 对比
    milvus_metric_type: str = "COSINE"
    milvus_index_type: str = "FLAT"
    knowledge_dir: str = str(ROOT / "xiaozhi" / "knowledge")
    manifest_path: str = ""  # 留空则按集合名自动生成（不同集合不共用清单）
    # ---------- Phase 6：知识库单写者 ----------
    # true：启动时在 Web 进程内灌库（一期行为，单实例开发/内网演示）；
    # false：只做**只读挂载**（连现有集合 + 建稀疏索引），灌库交给
    #   `scripts/ingest_knowledge.py` 单写者 Job —— 多实例并发写同一集合
    #   会产生半成品索引与清单互相覆盖。production 门禁强制 false。
    rag_ingest_on_startup: bool = True
    # true：只读挂载必须拿到非空索引，否则拒绝启动（生产要求）；
    # false：索引空/不可达时降级为"无知识检索"，/health 仍 ok（开发友好）。
    rag_require_index: bool = False
    # ---------- Phase 7：知识条目合规元数据 ----------
    # 知识库 markdown 必须在 frontmatter 里声明 source / reviewer /
    # reviewed_at / expires_at（医疗内容要可溯源、可追责）。
    # true：启动与灌库都**严格校验**，有缺失/过期条目则拒绝（生产要求）；
    # false：只告警不阻断（开发友好；存量知识库还没补齐时也能跑）。
    rag_require_doc_meta: bool = False

    # ---------- 检索 ----------
    rag_max_results: int = 2
    rag_dense_top_k: int = 20
    rag_sparse_top_k: int = 20
    # 阈值必须跟分块策略一起标定（见 踩坑与优化记录.md 3.11）
    rag_dense_min_score: float = 0.35
    # 稠密检索异步侧等待上限（秒）+ 跨请求熔断器，避免 Milvus 故障拖垮聊天请求
    rag_dense_timeout_seconds: float = 2.5
    rag_dense_breaker_threshold: int = 3
    rag_dense_breaker_recovery_seconds: float = 30.0
    # 专家名单不参与聊天 RAG，只通过"查询科室专家"工具暴露
    rag_excluded_files: List[str] = Field(default_factory=lambda: ["doctors.md"])

    # ---------- 数据库 ----------
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str = "root"
    mysql_password: str = "123456"
    mysql_database: str = "guiguxiaozhi"
    mongo_uri: str = "mongodb://localhost:27017"
    mongo_database: str = "chat_memory_db"
    # Phase 5（P1-01，灰度默认关）：会话存储快速失败模式。
    # true：Mongo strict（故障抛 RepositoryUnavailable 不伪装空历史）+ 不包
    #   Resilient 本地文件降级 + chat 前置 ping 探测失败返回 503；
    # false：一期行为（Resilient 降级），内网演示/开发不受影响。
    # production 门禁强制要求 true（config_guard 第 7 项）。
    storage_fail_fast: bool = False

    # ---------- Phase 5（P1-02）：任务生命周期持久化（灰度默认关） ----------
    # true：AgentTask/AgentExecution/ToolExecution/TaskEvent 落 MySQL，
    #   启动时执行崩溃恢复扫描（超时 RUNNING→INTERRUPTED、STARTED→UNKNOWN）；
    # false：一期行为（请求内局部状态），引擎零额外开销。
    task_tracking_enabled: bool = False
    # 恢复扫描：运行超过该秒数且无更新的 execution 视为进程已死
    task_stale_after_seconds: float = 600.0

    # B3-2（D1 决策）：写操作 STARTED 强保证的策略开关。
    # false（默认）= 灰度关闭（task_tracker=None）时写操作照常放行；
    # true = 必须装配 task_tracker，否则**启动即失败**（组合根校验），
    # 而不是把「写操作全部不可用」留给每个请求在运行期才发现。
    require_started_for_writes: bool = False

    # ---------- B3-1：有界阻塞 IO 执行器 ----------
    # 同步 Mongo / MySQL / HIS / 探针调用统一经它调度；max_inflight 是
    # 「执行中 + 排队中」的上限，超限时在 async 层排队等待，不静默丢弃。
    io_max_workers: int = 8
    io_max_inflight: int = 64
    io_drain_timeout_seconds: float = 10.0

    # ---------- 记忆 ----------
    memory_max_messages: int = 20
    memory_token_budget: int = 4000
    # B8：完整 prompt 预算 = min(memory_token_budget, ollama_num_ctx - 安全余量)
    # 扣除工具 schema 与消息协议 overhead 后再分配画像/历史/RAG/摘要
    context_safety_margin_tokens: int = 512
    context_protocol_overhead_per_message: int = 4
    context_base_overhead_tokens: int = 8

    # ---------- 运行时 ----------
    max_turns: int = 6
    max_tool_calls: int = 8  # 单请求内最大工具调用次数，防死循环
    request_timeout: float = 300.0

    # ---------- 工具权限 ----------
    permissions_file: str = str(ROOT / "config" / "permissions.yaml")
    # 无用户交互通道时，ASK 级工具的处理方式：
    #   allow —— 放行（用户确认已由系统提示词的对话流程承担，权限层只做越权防护）
    #   deny  —— 拒绝（更严格，适合生产环境按需开启）
    permission_no_ui: str = "allow"
    # Phase 2 审批闭环（灰度默认关）：开启后写工具必须先经用户明确确认，
    # 凭一次性 token 才能执行；关闭时 SecureToolExecutor 行为与一期完全一致。
    approval_enabled: bool = False
    approval_ttl_seconds: float = 120.0

    # ---------- 可靠性 ----------
    retry_backoff_base: float = 0.1
    circuit_failure_threshold: int = 3
    circuit_recovery_timeout: float = 30.0
    tool_failure_threshold: int = 3  # 单请求内某工具连续失败 N 次即熔断该工具
    drain_timeout: float = 10.0

    # ---------- 限流 ----------
    enable_rate_limit: bool = True
    rate_limit_max_requests: int = 30
    rate_limit_window_seconds: float = 60.0
    # Phase 6：限流后端。memory = 进程内滑动窗口（一期行为，单实例）；
    # redis = 共享计数（多实例额度一致）。redis 不可达时**拒绝启动**，
    # 不静默退回进程内 —— 退回后每个实例各有一份额度，等于额度被实例数放大。
    rate_limit_backend: str = "memory"
    redis_url: str = "redis://localhost:6379/0"  # 只在 rate_limit_backend=redis 时使用
    rate_limit_redis_prefix: str = "xiaozhi:rl"

    # ---------- 患者画像（P2 长期记忆，灰度默认关） ----------
    profile_enabled: bool = False
    # 每积累 N 轮新消息抽取一次画像
    profile_extract_interval_turns: int = 6
    # Fernet 密钥；开启画像时必填，缺失则画像模块整体禁用（敏感字段必须密文落库）
    profile_secret_key: str = ""
    # B5：HMAC 派生 user_key 的服务端密钥；留空时回落 profile_secret_key。
    # 无密钥时 fail-closed（绝不退回裸 SHA-256 / 裸身份证号）。
    profile_key_hmac_secret: str = ""
    # B5：画像抽取受控后台任务管理器（并发上限 / 超时 / 队列长度 / 停机收尾）
    profile_task_max_concurrency: int = 2
    profile_task_timeout_seconds: float = 30.0
    profile_task_max_pending: int = 64

    # ---------- 预约敏感字段保护（Phase 8-B / 审计 P0-06，灰度默认关）----------
    # true ：身份证号以 enc:v1:<fernet> 密文落 id_card，查重/唯一约束改用
    #        id_card_hash（HMAC），展示用 id_card_masked；
    # false：一期行为（明文落库、按明文查重），SQL 逐字不变。
    # 开启前必须先跑 scripts/pii_protect_appointments.py 回填存量行，
    # 否则老记录查不到（hash 为空），用户会被判成"从未约过"。
    pii_protection_enabled: bool = False
    # Fernet 密钥（32 字节 urlsafe-base64）。开启时必填，缺失**拒绝启动**——
    # "以为加密了其实还是明文"比不加密更危险。
    pii_secret_key: str = ""

    # ---------- 医疗回复出口扫描（Phase 9-A，默认开）----------
    # 入口拦截管"越界请求不生成"，这里管"正常请求但模型自己漏出用药/诊断"。
    # 命中即丢弃该句并在结尾追加固定说明；整段命中则换成固定话术。
    # 只有做对照实验/回放历史行为时才需要关（关掉只会增加漏出风险）。
    medical_output_guard_enabled: bool = True

    # ---------- 认证（Phase 1，灰度默认关）----------
    # auth_enabled=false：完全沿用一期行为（memoryId/userId 由请求体自报，前端零改动）；
    # auth_enabled=true ：/xiaozhi/chat 必须带 Bearer token，memoryId 必须是服务端
    #   签发的 session_id 且归属该主体；运维端点需 ops:read scope。
    # 正式环境换 OIDC/网关时只换签发方，TokenService.verify 契约不变。
    auth_enabled: bool = False
    auth_secret_key: str = ""  # JWT HS256 签名密钥（开启时必填，生产要求 ≥32 字符）
    auth_bootstrap_secret: str = ""  # 本地过渡：/api/v1/auth/token 的换取凭证
    auth_token_ttl_seconds: int = 3600
    auth_issuer: str = "xiaozhi-local"
    auth_audience: str = "xiaozhi-chat"  # JWT 受众，防止别处签发的 token 被本服务接受
    auth_ops_subjects: List[str] = Field(default_factory=list)  # 可访问运维端点的主体

    # ---------- HTTP 边界（Phase 8-C）----------
    # 安全响应头：nosniff / DENY / no-referrer / no-store。纯响应头，
    # 前端零感知；关掉只会让浏览器更容易把响应往别的方向解释。
    security_headers_enabled: bool = True
    # CORS 白名单。**默认为空 = 不挂 CORS 中间件**（前端走 Vite 代理同源访问）。
    # 填了才启用；"*" 与凭证互斥（装配层自动关 credentials）。
    cors_allowed_origins: List[str] = Field(default_factory=list)
    # 请求体上限（字节）。JSON body 是一次读进内存的，没有上限就是内存放大器。
    # chunked 传输无 Content-Length，本项不拦 —— 公网部署必须在网关配
    # max_client_body_size（见 docs/ops-runbook.md）。
    max_request_bytes: int = 262_144

    # ---------- 可观测 ----------
    log_level: str = "INFO"
    json_logs: bool = True
    enable_metrics: bool = True
    trace_max: int = 500
    trace_persist_dir: str = str(ROOT / "logs" / "traces")
    audit_log_path: str = str(ROOT / "logs" / "audit.jsonl")
    # ---------- Phase 6：审计 fail-closed 与集中存储 ----------
    # true：任一审计 sink 写失败即拒绝执行工具（「无法留痕的操作不执行」）；
    # false：一期行为（写失败只告警，不影响主流程）。
    # production 门禁强制 true（config_guard 第 9 项）。
    audit_fail_closed: bool = False
    # 审计落地目标：file（本地 JSONL，默认）/ mongo（集中存储）/ file,mongo（双写）。
    # mongo 模式下启动先 ping，连不上直接拒绝启动 —— 审计降级成本地文件
    # 等于集中库里查不到，运维会以为"没有操作发生过"。
    audit_sink: str = "file"
    audit_mongo_database: str = "chat_memory_db"
    audit_mongo_collection: str = "audit_events"

    @property
    def is_production(self) -> bool:
        """是否以生产形态启动（大小写与 prod 别名不敏感）"""
        return self.app_env.strip().lower() in ("production", "prod")

    @property
    def mysql_url(self) -> str:
        return (
            f"mysql://{self.mysql_user}:{self.mysql_password}"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_database}"
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取全局配置（单例）"""
    return Settings()


def reset_settings() -> None:
    """重置配置（测试用）"""
    get_settings.cache_clear()
