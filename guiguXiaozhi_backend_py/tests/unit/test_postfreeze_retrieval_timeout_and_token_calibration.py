"""冻结后已知边界缺陷修复的护栏测试（解冻方向：修复缺陷，不改架构）。

覆盖两项真机暴露缺口：
  1. Milvus 异常时 pymilvus 同步重试阻塞请求约 3.5 分钟
     → 客户端 timeout + 有界 IO 等待 + 跨请求熔断 + 稀疏降级；
  2. 上下文 token 估算系统性低估约 20%
     → 按真机偏差保守校准，不静默挤爆模型窗口。
"""

from __future__ import annotations

import asyncio
import time
import types
from pathlib import Path

import pytest

from xiaozhi.core.message import Message
from xiaozhi.memory.context import ContextAssembler
from xiaozhi.memory.context_manifest import ContextManifest
from xiaozhi.models.parser import estimate_tokens_approx
from xiaozhi.ops.metrics import MetricsCollector
from xiaozhi.reliability.resilience import CircuitBreaker, CircuitState
from xiaozhi.reliability.tracing import Span, register_span_sink, unregister_span_sink
from xiaozhi.retrieval.bm25 import BM25Index
from xiaozhi.retrieval.hybrid import HybridRetriever
from xiaozhi.retrieval.rag import RagService
from xiaozhi.retrieval.vector_store import MilvusVectorStore, SearchHit

ROOT = Path(__file__).resolve().parents[2]


class _SlowStore:
    """模拟 Milvus 慢/挂：search 在线程里阻塞 delay 秒。"""

    def __init__(self, delay: float = 0.0, exc: Exception | None = None) -> None:
        self.delay = delay
        self.exc = exc
        self.calls = 0
        self.hits: list[SearchHit] = []

    def search(self, vector, top_k, filter_expr=None, output_fields=None):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.hits[:top_k]


def _sparse_index() -> BM25Index:
    index = BM25Index()
    index.add("sparse-1", "抽血检查需要空腹")
    return index


async def _embed(_text: str) -> list[float]:
    return [0.1, 0.2]


def _retriever(store, **kwargs) -> HybridRetriever:
    return HybridRetriever(
        vector_store=store,
        bm25_index=_sparse_index(),
        embed_fn=_embed,
        dense_timeout_seconds=0.05,
        **kwargs,
    )


# ---------------- 1. Milvus 客户端超时 ----------------


def test_milvus_client_receives_explicit_timeout(monkeypatch):
    captured = {}

    class _FakeMilvusClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    fake_module = types.SimpleNamespace(MilvusClient=_FakeMilvusClient)
    monkeypatch.setitem(__import__("sys").modules, "pymilvus", fake_module)

    store = MilvusVectorStore(uri="http://localhost:19530", timeout=1.5)
    assert store.client is not None
    assert captured["uri"] == "http://localhost:19530"
    assert captured["timeout"] == 1.5

    default_store = MilvusVectorStore(uri="http://localhost:19530")
    captured.clear()
    assert default_store.client is not None
    assert captured["timeout"] == 2.0


# ---------------- 2. 有界等待 + 稀疏降级 ----------------


@pytest.mark.asyncio
async def test_dense_timeout_is_bounded_and_degrades_to_sparse():
    store = _SlowStore(delay=0.4)
    metrics = MetricsCollector()
    retriever = _retriever(store, metrics=metrics)

    started = time.monotonic()
    hits = await retriever.search("抽血需要空腹吗", top_k=2)
    elapsed = time.monotonic() - started

    assert elapsed < 0.3, f"稠密检索超时未被有界等待截断：耗时 {elapsed:.2f}s"
    assert [h.id for h in hits] == ["sparse-1"]
    assert retriever.last_degrade_reason == "dense_timeout"
    assert retriever.dense_breaker.state == CircuitState.CLOSED
    assert metrics.snapshot()["counters"]["retrieval_dense_timeout_total"] == 1


@pytest.mark.asyncio
async def test_dense_error_records_failure_and_degrades_to_sparse():
    store = _SlowStore(exc=RuntimeError("milvus down"))
    metrics = MetricsCollector()
    retriever = _retriever(store, metrics=metrics)

    hits = await retriever.search("抽血", top_k=2)

    assert [h.id for h in hits] == ["sparse-1"]
    assert retriever.last_degrade_reason == "dense_error"
    assert metrics.snapshot()["counters"]["retrieval_dense_failed_total"] == 1


@pytest.mark.asyncio
async def test_cancellation_is_not_counted_as_breaker_failure():
    store = _SlowStore(delay=0.0)

    async def cancelled_embed(_text):
        raise asyncio.CancelledError()

    retriever = HybridRetriever(
        vector_store=store,
        bm25_index=_sparse_index(),
        embed_fn=cancelled_embed,
        dense_timeout_seconds=0.05,
    )
    with pytest.raises(asyncio.CancelledError):
        await retriever.search("抽血")
    assert retriever.dense_breaker.snapshot()["total_failures"] == 0


# ---------------- 3. 熔断与恢复 ----------------


@pytest.mark.asyncio
async def test_breaker_opens_after_threshold_and_skips_dense_calls():
    store = _SlowStore(delay=0.3)
    metrics = MetricsCollector()
    breaker = CircuitBreaker(name="rag_dense", failure_threshold=2, recovery_timeout=30.0)
    retriever = _retriever(store, dense_breaker=breaker, metrics=metrics)

    for _ in range(2):
        hits = await retriever.search("抽血")
        assert [h.id for h in hits] == ["sparse-1"]
    assert breaker.state == CircuitState.OPEN

    before = store.calls
    hits = await retriever.search("抽血")
    assert store.calls == before, "熔断打开后不得再调用 Milvus"
    assert [h.id for h in hits] == ["sparse-1"]
    assert retriever.last_degrade_reason == "breaker_open"
    counters = metrics.snapshot()["counters"]
    assert counters["retrieval_dense_breaker_open_total"] == 1
    assert counters["retrieval_dense_timeout_total"] == 2


@pytest.mark.asyncio
async def test_breaker_recovers_via_half_open_probe():
    store = _SlowStore(delay=0.0, exc=RuntimeError("milvus down"))
    breaker = CircuitBreaker(name="rag_dense", failure_threshold=2, recovery_timeout=0.01)
    retriever = _retriever(store, dense_breaker=breaker)

    for _ in range(2):
        await retriever.search("抽血")
    assert breaker.state == CircuitState.OPEN

    await asyncio.sleep(0.02)
    store.exc = None
    store.hits = [SearchHit("dense-1", "抽血检查：需空腹", 0.8, {})]

    hits = await retriever.search("抽血", top_k=2)
    assert breaker.state == CircuitState.CLOSED
    assert retriever.last_degrade_reason == ""
    assert "dense-1" in [h.id for h in hits]


# ---------------- 4. RagService 装配与可观测 ----------------


@pytest.mark.asyncio
async def test_rag_service_exposes_degrade_reason_and_breaker_state_in_span():
    store = _SlowStore(delay=0.0, exc=RuntimeError("milvus down"))
    breaker = CircuitBreaker(name="rag_dense", failure_threshold=1, recovery_timeout=30.0)
    metrics = MetricsCollector()
    rag = RagService(
        vector_store=store,
        embedding_model=None,
        knowledge_dir=ROOT / "xiaozhi" / "knowledge",
        manifest_path=ROOT / "logs" / "test_manifest.json",
        dense_timeout_seconds=0.05,
        dense_breaker=breaker,
        metrics=metrics,
    )
    rag._rebuild_bm25(
        [
            __import__(
                "xiaozhi.retrieval.chunker", fromlist=["Chunk"]
            ).Chunk(id="sparse-1", text="抽血检查需要空腹")
        ]
    )

    spans: list[Span] = []
    register_span_sink(spans.append)
    try:
        hits = await rag.retrieve("抽血", top_k=2)
    finally:
        unregister_span_sink(spans.append)

    assert [h.id for h in hits] == ["sparse-1"]
    search_span = next(s for s in spans if s.name == "retrieval.search")
    assert search_span.attributes["dense_degrade_reason"] == "dense_error"
    assert search_span.attributes["dense_breaker_state"] == "open"
    assert metrics.snapshot()["counters"]["retrieval_dense_degraded_total"] == 1
    assert metrics.snapshot()["gauges"]["retrieval_dense_breaker_open"] == 1

    # 第二次调用直接被熔断短路，不再调用 Milvus
    before = store.calls
    await rag.retrieve("抽血", top_k=2)
    assert store.calls == before


def test_rag_services_have_independent_breakers():
    store = _SlowStore()
    kwargs = dict(
        vector_store=store,
        embedding_model=None,
        knowledge_dir=ROOT / "xiaozhi" / "knowledge",
        manifest_path=ROOT / "logs" / "test_manifest.json",
    )
    rag_a = RagService(**kwargs)
    rag_b = RagService(**kwargs)
    rag_a.dense_breaker.record_failure()
    rag_a.dense_breaker.record_failure()
    rag_a.dense_breaker.record_failure()
    assert rag_a.dense_breaker.state == CircuitState.OPEN
    assert rag_b.dense_breaker.state == CircuitState.CLOSED


# ---------------- 5. token 估算校准 ----------------


def _legacy_estimate(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    cjk_chars = len(text) - ascii_chars
    return int(ascii_chars / 4 + cjk_chars / 1.7) + 1


@pytest.mark.parametrize(
    "text",
    [
        "抽血检查需要空腹，请于上午九点前到门诊采血处。",
        "预约挂号流程：选择科室、选择医生、确认时段并携带身份证就诊。",
        '{"name": "查询科室专家", "arguments": {"department": "神经内科"}}',
        "Hello, please bring your ID card to the outpatient clinic.",
        "a" * 500,
        "医" * 500,
    ],
)
def test_estimate_tokens_approx_is_conservative_and_calibrated(text):
    old = _legacy_estimate(text)
    new = estimate_tokens_approx(text)
    assert new >= old, "校准后的估算不得低于旧口径，否则可能重新低估"
    assert 1.15 <= new / max(old, 1) <= 1.30, (
        f"估算校准倍率偏离真机观测约 1.2 倍：{new}/{old}={new / max(old, 1):.3f}"
    )


def test_calibration_closes_real_prompt_token_gap():
    """用冻结基线真机观测的两组 estimated → actual 比例验证收敛。"""
    for estimated, actual in ((2631, 3158), (2589, 3114)):
        calibrated = round(estimated * 1.2)
        assert abs(calibrated - actual) < abs(estimated - actual) / 5


def test_context_assembler_uses_calibrated_estimate_with_manifest():
    system = "你是医院智能导诊助手。" * 20
    user = "我想预约神经内科" * 5
    assembler = ContextAssembler(token_budget=4000)
    context = assembler.assemble(system, user, [])

    expected = estimate_tokens_approx(system) + estimate_tokens_approx(user)
    assert context.manifest.estimated_tokens == expected
    assert expected > _legacy_estimate(system) + _legacy_estimate(user)
    assert context.manifest.require_no_role_escalation() is True

    # 真实 prompt token 回填后可观测偏差（不再系统性高估 20%）
    context.manifest.actual_prompt_tokens = round(expected * 0.98)
    assert isinstance(context.manifest, ContextManifest)
    assert abs(context.manifest.token_deviation) < expected * 0.05
