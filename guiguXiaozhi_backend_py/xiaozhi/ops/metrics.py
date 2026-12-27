"""运行指标采集（对应 PLAN.md「3.4.5 指标」）。

不引入 prometheus_client 之类的依赖：进程内计数器 + 有界直方图即可覆盖
QPS / P50 / P95 / 错误率 / 工具成功率 / 空响应重试率 / 降级次数，
通过 ``GET /metrics`` 暴露，也便于单测断言。
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Iterator, List, Optional

DEFAULT_COUNTERS = (
    "requests_total",
    "errors_total",
    "tool_calls_total",
    "tool_calls_success",
    "tool_calls_failed",
    "llm_calls_total",
    "empty_response_retries",
    "false_confirmation_retries",
    "degraded_total",
    "rate_limited_total",
    "hallucination_suspected",
    "hallucination_fallbacks",
    "false_confirmation_truncated",
    "narrated_tool_call_retries",
    "textual_tool_call_truncated",
    # Phase 6：审计写盘失败次数。fail-closed 时每次失败都会拒绝执行，
    # 这个计数器是「为什么工具突然全部不可用」的第一现场。
    "audit_write_failed_total",
    # Phase 6：共享限流后端（Redis）故障次数。非零意味着聊天正在 503。
    "rate_limit_backend_errors_total",
    # Phase 7：医疗安全分流次数（按处置类型分开计数）。
    # 急症计数是上线后的**业务看板第一行**：它同时说明"分流在工作"
    # 和"有多少用户是按急症主诉进来的"。
    "medical_emergency_total",
    "medical_self_harm_total",
    "medical_out_of_scope_total",
    # 放行但注入了医疗边界提示的次数（正常医疗咨询的规模）
    "medical_boundary_prompt_total",
    # 纯问候走确定性快路径的次数（首句秒回，未进入模型）
    "greeting_fast_path_total",
    # 预约填单里给出本院不存在的科室，被确定性守卫拦下的次数
    # （拦下即不进模型、不进工具、不弹审批窗）
    "appointment_department_guard_total",
    # 工具参数里被掩码的身份证在**执行前**还原为真值的次数
    # （落库/展示仍掩码；不还原会导致「身份证号格式有误」而约不成）
    "id_card_restored_total",
    # B3-2：工具执行前 STARTED 落库失败的次数（只读放行但必须留痕）
    "task_started_failed_total",
    # B3-2：其中**写工具**被拒绝进入执行阶段的次数（规则 8 强保证生效次数）
    "task_started_failed_write_total",
    # B3-3：Run 终态 outcome（与 run_cancelled_total / run_unhandled_error_total 并列）
    "run_completed_total",
    "run_timeout_total",
    # B3-3：任务终态待对账 / 待核查（写工具 UNKNOWN、执行后审计失败）
    "task_unknown_total",
    "task_needs_review_total",
    # B3-3：工具执行结果不确定（工具返回 UNKNOWN 或写工具执行中被取消）
    "tool_unknown_total",
    # B7：工具级 timeout_seconds 触发（写工具转 UNKNOWN，只读为确定失败）
    "tool_timeout_total",
    # B7：逐工具 permissions_required 校验拒绝
    "tool_scope_denied_total",
    # B7：工具返回 JSON 结果不符合 result_schema
    "tool_result_schema_violation_total",
    # B3-3：工具已执行但执行后审计写入失败（副作用已发生，须对账）
    "audit_after_failed_total",
    # B4：本次会话消息未持久化（CAS 冲突放弃写入 / 存储异常）的次数。
    # 非零表示"模型已回答但记忆未保存"（memory 降级），不是业务写未知。
    "memory_save_not_persisted_total",
    # B4：读历史时发现未完成 Turn（只有 user 没有 assistant 等）的次数
    "memory_incomplete_turn_total",
    # B8：系统提示 + 当前输入 + 工具 schema + 协议开销超预算被明确拒绝的次数
    "context_budget_exceeded_total",
    # 冻结后边界修复：稠密检索有界等待 / 熔断降级
    "retrieval_dense_timeout_total",
    "retrieval_dense_failed_total",
    "retrieval_dense_breaker_open_total",
    "retrieval_dense_degraded_total",
    # B5：受控画像后台任务（并发上限 / 超时 / 异常 / 拒绝）
    "profile_task_submitted_total",
    "profile_task_completed_total",
    "profile_task_failed_total",
    "profile_task_timeout_total",
    "profile_task_rejected_total",
    # B5：画像可信身份 fail-closed 拦截（无服务端绑定 key / 删除 tombstone active）
    "profile_inject_blocked_total",
    "profile_extract_blocked_total",
    # B5：画像删除任务完成 / 失败（向量删除失败不计完成）
    "profile_forget_completed_total",
    "profile_forget_failed_total",
)


@dataclass
class HistogramSummary:
    count: int = 0
    avg_ms: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    max_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "count": self.count,
            "avg_ms": round(self.avg_ms, 2),
            "p50_ms": round(self.p50_ms, 2),
            "p95_ms": round(self.p95_ms, 2),
            "max_ms": round(self.max_ms, 2),
        }


class MetricsCollector:
    """线程安全的进程内指标收集器"""

    def __init__(self, max_samples: int = 1000, clock=time.monotonic) -> None:
        self._max_samples = max(1, max_samples)
        self._clock = clock
        self._started_at = clock()
        self._lock = threading.Lock()
        self._counters: Dict[str, float] = {name: 0.0 for name in DEFAULT_COUNTERS}
        self._gauges: Dict[str, float] = {}
        self._histograms: Dict[str, Deque[float]] = {}

    # ---------- 写入 ----------

    def inc(self, name: str, value: float = 1.0) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0.0) + value

    def set_gauge(self, name: str, value: float) -> None:
        with self._lock:
            self._gauges[name] = float(value)

    def observe(self, name: str, value_ms: float) -> None:
        with self._lock:
            bucket = self._histograms.setdefault(
                name, deque(maxlen=self._max_samples)
            )
            bucket.append(float(value_ms))

    @contextmanager
    def timer(self, name: str = "request_duration_ms") -> Iterator[None]:
        start = self._clock()
        try:
            yield
        finally:
            self.observe(name, (self._clock() - start) * 1000)

    # ---------- 业务封装 ----------

    def record_request(self, *, ok: bool = True, degraded: bool = False) -> None:
        self.inc("requests_total")
        if not ok:
            self.inc("errors_total")
        if degraded:
            self.inc("degraded_total")

    def record_tool(self, name: str, success: bool) -> None:
        self.inc("tool_calls_total")
        self.inc("tool_calls_success" if success else "tool_calls_failed")
        self.inc(f"tool.{name}.{'success' if success else 'failed'}")

    def record_llm(self, duration_ms: float) -> None:
        self.inc("llm_calls_total")
        self.observe("llm_duration_ms", duration_ms)

    # ---------- 读取 ----------

    @staticmethod
    def _summarize(values: Deque[float]) -> HistogramSummary:
        if not values:
            return HistogramSummary()
        ordered = sorted(values)
        count = len(ordered)

        def percentile(q: float) -> float:
            index = max(0, math.ceil(q * count) - 1)
            return ordered[min(index, count - 1)]

        return HistogramSummary(
            count=count,
            avg_ms=sum(ordered) / count,
            p50_ms=percentile(0.50),
            p95_ms=percentile(0.95),
            max_ms=ordered[-1],
        )

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            histograms = {k: deque(v, maxlen=self._max_samples) for k, v in self._histograms.items()}
            uptime = max(self._clock() - self._started_at, 1e-6)
        return {
            "uptime_seconds": round(uptime, 2),
            "counters": {k: round(v, 3) for k, v in sorted(counters.items())},
            "gauges": gauges,
            "histograms": {k: self._summarize(v).to_dict() for k, v in sorted(histograms.items())},
        }

    def raw_samples(self, prefix: str = "") -> Dict[str, List[float]]:
        """原始直方图样本（毫秒）。

        只给 Prometheus 导出用：``snapshot()`` 里只有 count/avg/p50/p95，
        而算 Prometheus 直方图的 ``_bucket`` 需要原始分布。返回副本，
        调用方遍历时不会持有锁。
        """
        with self._lock:
            return {
                name: list(values)
                for name, values in self._histograms.items()
                if name.startswith(prefix)
            }

    def summary(self) -> Dict[str, Any]:
        """给运维看的精简视图"""
        snap = self.snapshot()
        counters = snap["counters"]
        requests = counters.get("requests_total", 0.0)
        tools = counters.get("tool_calls_total", 0.0)
        latency = snap["histograms"].get("request_duration_ms", {})

        def ratio(num: float, den: float) -> float:
            return round(num / den, 4) if den else 0.0

        # uptime 在 snapshot 里被四舍五入到 2 位，刚启动时可能是 0.0
        uptime = max(float(snap["uptime_seconds"]), 1e-6)
        return {
            "requests_total": requests,
            "qps_avg": round(requests / uptime, 3),
            "error_rate": ratio(counters.get("errors_total", 0.0), requests),
            "tool_success_rate": ratio(counters.get("tool_calls_success", 0.0), tools),
            "empty_response_retries": counters.get("empty_response_retries", 0.0),
            "degraded_total": counters.get("degraded_total", 0.0),
            "rate_limited_total": counters.get("rate_limited_total", 0.0),
            "hallucination_suspected": counters.get("hallucination_suspected", 0.0),
            "hallucination_fallbacks": counters.get("hallucination_fallbacks", 0.0),
            "false_confirmation_truncated": counters.get(
                "false_confirmation_truncated", 0.0
            ),
            "narrated_tool_call_retries": counters.get(
                "narrated_tool_call_retries", 0.0
            ),
            "textual_tool_call_truncated": counters.get(
                "textual_tool_call_truncated", 0.0
            ),
            "audit_write_failed_total": counters.get("audit_write_failed_total", 0.0),
            "latency": latency,
        }

    def reset(self) -> None:
        with self._lock:
            self._counters = {name: 0.0 for name in DEFAULT_COUNTERS}
            self._gauges.clear()
            self._histograms.clear()
            self._started_at = self._clock()
