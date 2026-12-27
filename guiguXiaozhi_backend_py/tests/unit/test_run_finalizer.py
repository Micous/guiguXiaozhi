"""B3-4 护栏：``RunFinalizer`` 抽取不改行为、不改事件顺序。

《B3-调研与分批实施方案》§3 B3-4 行与 §4 D3 要求：终态语义在 B3-3 定死之后，
把 ``_finalize_response_gate`` / ``_persist_and_extract`` / ``_finalize``
平移到协作者，``finalize(outcome, ...)`` 以权威 outcome 为入口，``EnginePhases``
只保留委托壳，并复用 B2 的逐字等价证明。本文件重点钉住：

1. 委托壳与协作者本体逐字等价（事件类型/metadata、messages、state、result、
   metrics、画像抽取调用）；
2. 协作者实例不保存任何请求级状态（共享实例被并发请求复用）；
3. 运行时依赖按调用从引擎现取，构造后替换 ``metrics`` / ``conversation_store`` /
   ``profile_service`` / ``task_tracker`` 仍生效；
4. ``finalize(outcome, ...)`` 的终态映射：``completed`` 沿用 B3-3 优先级，
   非 ``completed`` 与 ``run()`` finally 兜底同口径；
5. 落库失败降级、画像抽取只在落库成功后触发、收尾取消时抛 ``CancelledError``；
6. ``run()`` 正常路径与短路路径都经 ``RunFinalizer`` 收口且事件序列不变。

全部用 fake，不依赖 Ollama / Milvus / MySQL / MongoDB。
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from xiaozhi.core.message import ToolCall  # noqa: E402
from xiaozhi.core.tool import ToolResult  # noqa: E402
from xiaozhi.models.ollama import ChatTurn  # noqa: E402
from xiaozhi.ops.metrics import MetricsCollector  # noqa: E402
from xiaozhi.repositories.task_repo import InMemoryTaskRepository  # noqa: E402
from xiaozhi.runtime.engine import AgentEngineResultHolder  # noqa: E402
from xiaozhi.runtime.intent import GREETING_REPLY  # noqa: E402
from xiaozhi.runtime.response_gate import UNKNOWN_NOTICE  # noqa: E402
from xiaozhi.runtime.run_finalizer import RunFinalizer, terminal_status  # noqa: E402
from xiaozhi.runtime.state import TurnState  # noqa: E402
from xiaozhi.runtime.task_tracker import TaskTracker  # noqa: E402
from tests.unit.test_engine_reliability import (  # noqa: E402
    FakeChatModel,
    collect,
    make_engine,
)


# ---------------------------------------------------------------- fake 依赖


class RecordingStore:
    def __init__(self):
        self.saved = []

    async def load(self, memory_id, limit=20):
        return []

    async def save(self, memory_id, messages):
        self.saved.append((memory_id, list(messages)))

    async def close(self):
        return None


class FailingStore:
    async def load(self, memory_id, limit=20):
        return []

    async def save(self, memory_id, messages):
        raise RuntimeError("mongo down")

    async def close(self):
        return None


class RecordingProfileService:
    def __init__(self):
        self.calls = []

    async def maybe_extract(self, user_input, messages, *, trace_id=""):
        self.calls.append((user_input, list(messages), trace_id))


class RecordingTracker:
    """只记录 finish/lock_status 的假 tracker（task_id 可显式指定）。"""

    def __init__(self, task_id="task-1"):
        self.task_id = task_id
        self.locks = []
        self.finished = []

    def lock_status(self, status):
        self.locks.append(status)

    def finish(self, status="SUCCEEDED"):
        self.finished.append(status)


def _make_engine(**kwargs):
    return make_engine(FakeChatModel([]), **kwargs)


def _seq(events):
    return [e.event_type.value for e in events]


def _message_digest(messages):
    return [
        (m.role.value, m.content, m.tool_call_id, m.tool_name, m.is_error)
        for m in messages
    ]


def _write_unknown_state():
    state = TurnState(write_operation=True)
    state.record_write_result(
        "预约挂号",
        ToolResult.ok("处理中", authoritative_status="UNKNOWN"),
    )
    return state


def _busy_state():
    state = TurnState(
        narrative_text="我来帮您查询",
        final_reply_text="呼吸内科明天有号源",
        booking_executed_success=True,
        corrective_used=1,
    )
    return state


# ---------------------------------------------------------------- 逐阶段采集


async def _collect_gate(
    engine, *, use_delegate: bool, state=None, result=None, trace_id="t-b3-4"
):
    state = _write_unknown_state() if state is None else state
    result = AgentEngineResultHolder() if result is None else result
    if result.text == "":
        result.text = "已为您预约成功"
    if use_delegate:
        gen = engine._finalize_response_gate(state, result, trace_id)
    else:
        gen = engine._run_finalizer.finalize_response_gate(
            state=state,
            result=result,
            trace_id=trace_id,
            metrics=engine.metrics,
        )
    events = [e async for e in gen]
    return events, state, result


async def _collect_persist(
    engine,
    *,
    use_delegate: bool,
    state=None,
    result=None,
    history=None,
    user_input="帮我预约明天呼吸内科",
    memory_id="mem-1",
    trace_id="t-b3-4",
):
    state = _busy_state() if state is None else state
    result = AgentEngineResultHolder() if result is None else result
    result.text = "呼吸内科明天有号源"
    result.tool_calls = [ToolCall(id="c1", name="查询是否有号源", arguments={"dept": "呼吸内科"})]
    history = [] if history is None else history
    kwargs = dict(
        memory_id=memory_id,
        history=history,
        user_input=user_input,
        state=state,
        result=result,
        trace_id=trace_id,
    )
    if use_delegate:
        gen = engine._persist_and_extract(**kwargs)
    else:
        gen = engine._run_finalizer.persist_and_extract(
            **kwargs,
            persister=engine.persister,
            conversation_store=engine.conversation_store,
            profile_service=engine.profile_service,
        )
    events = [e async for e in gen]
    return events, state, result


async def _collect_finalize(
    engine,
    *,
    use_delegate: bool,
    outcome="completed",
    state=None,
    result=None,
    turns=2,
    started=None,
    trace_id="t-b3-4",
):
    state = TurnState() if state is None else state
    result = AgentEngineResultHolder() if result is None else result
    started = time.monotonic() if started is None else started
    if use_delegate:
        gen = engine._finalize(
            result=result,
            state=state,
            turns=turns,
            trace_id=trace_id,
            started=started,
        )
    else:
        gen = engine._run_finalizer.finalize(
            outcome,
            result=result,
            state=state,
            turns=turns,
            trace_id=trace_id,
            started=started,
            metrics=engine.metrics,
            task_tracker=engine.task_tracker,
        )
    events = [e async for e in gen]
    return events, state, result


# ---------------------------------------------------------------- 装配契约


def test_run_finalizer_holds_no_request_state():
    """共享实例上不能缓存任何请求级/运行时依赖。"""
    engine, _ = _make_engine()
    assert isinstance(engine._run_finalizer, RunFinalizer)
    assert vars(engine._run_finalizer) == {}
    for forbidden in (
        "metrics", "persister", "conversation_store", "profile_service",
        "task_tracker", "state", "result", "history",
    ):
        assert not hasattr(engine._run_finalizer, forbidden)


async def test_replaced_dependencies_after_construction_are_used():
    """构造后替换 metrics / store / profile_service 必须生效（不能在构造期快照）。"""
    engine, old_metrics = _make_engine()
    new_metrics = MetricsCollector()
    new_store = RecordingStore()
    new_profile = RecordingProfileService()
    engine.metrics = new_metrics
    engine.conversation_store = new_store
    engine.profile_service = new_profile

    await _collect_gate(engine, use_delegate=True)
    await _collect_persist(engine, use_delegate=True)
    for _ in range(5):
        await asyncio.sleep(0)
    await _collect_finalize(engine, use_delegate=True)

    assert new_metrics.snapshot()["counters"]["response_gate_blocks"] == 1
    assert len(new_store.saved) == 1
    assert len(new_profile.calls) == 1
    assert new_metrics.snapshot()["histograms"]["request_duration_ms"]["count"] == 1
    old_counters = old_metrics.snapshot()["counters"]
    assert old_counters.get("response_gate_blocks", 0) == 0
    assert "request_duration_ms" not in old_metrics.snapshot()["histograms"]


# ---------------------------------------------------------------- 委托等价


async def test_delegate_and_finalizer_gate_are_behavior_equivalent():
    engine, _ = _make_engine()

    d_events, d_state, d_result = await _collect_gate(engine, use_delegate=True)
    c_events, c_state, c_result = await _collect_gate(engine, use_delegate=False)

    assert _seq(d_events) == _seq(c_events) == ["text_response", "degraded"]
    assert [e.metadata for e in d_events] == [e.metadata for e in c_events]
    assert d_events[0].metadata == {"delta": UNKNOWN_NOTICE}
    assert d_events[1].metadata == {
        "component": "response_gate",
        "reason": "unknown_write",
    }
    assert d_result.text == c_result.text == UNKNOWN_NOTICE
    assert d_state.final_reply_text == c_state.final_reply_text == UNKNOWN_NOTICE


async def test_delegate_and_finalizer_persist_are_behavior_equivalent():
    engine_d, metrics_d = _make_engine()
    engine_c, metrics_c = _make_engine()
    store_d, profile_d = RecordingStore(), RecordingProfileService()
    store_c, profile_c = RecordingStore(), RecordingProfileService()
    engine_d.conversation_store = store_d
    engine_d.profile_service = profile_d
    engine_c.conversation_store = store_c
    engine_c.profile_service = profile_c

    d_events, d_state, d_result = await _collect_persist(engine_d, use_delegate=True)
    c_events, c_state, c_result = await _collect_persist(engine_c, use_delegate=False)
    for _ in range(5):
        await asyncio.sleep(0)

    assert _seq(d_events) == _seq(c_events) == []
    assert d_result.degraded == c_result.degraded is False
    assert len(store_d.saved) == len(store_c.saved) == 1
    assert store_d.saved[0][0] == store_c.saved[0][0] == "mem-1"
    assert _message_digest(store_d.saved[0][1]) == _message_digest(store_c.saved[0][1])
    assert len(profile_d.calls) == len(profile_c.calls) == 1
    assert profile_d.calls[0][0] == profile_c.calls[0][0]
    assert _message_digest(profile_d.calls[0][1]) == _message_digest(profile_c.calls[0][1])
    assert profile_d.calls[0][2] == profile_c.calls[0][2] == "t-b3-4"


async def test_delegate_and_finalizer_finalize_are_behavior_equivalent():
    engine_d, metrics_d = _make_engine()
    engine_c, metrics_c = _make_engine()
    repo_d, repo_c = InMemoryTaskRepository(), InMemoryTaskRepository()
    tracker_d, tracker_c = TaskTracker(repo_d), TaskTracker(repo_c)
    task_d, exec_d = tracker_d.begin(subject_id="u1", session_id="mem-1")
    task_c, exec_c = tracker_c.begin(subject_id="u1", session_id="mem-1")
    engine_d.task_tracker = tracker_d
    engine_c.task_tracker = tracker_c

    def build():
        state = TurnState(
            task_id=task_d if build.first else task_c,
            execution_id=exec_d if build.first else exec_c,
            task_tracker=tracker_d if build.first else tracker_c,
            corrective_used=2,
            approval_auto_executed=True,
        )
        build.first = False
        result = AgentEngineResultHolder()
        result.text = "好的"
        result.tool_calls = [ToolCall(id="c1", name="查询是否有号源", arguments={})]
        result.degraded = True
        return state, result

    build.first = True
    d_state, d_result = build()
    c_state, c_result = build()
    started = time.monotonic() - 0.01

    d_events, _, _ = await _collect_finalize(
        engine_d,
        use_delegate=True,
        state=d_state,
        result=d_result,
        turns=3,
        started=started,
    )
    c_events, _, _ = await _collect_finalize(
        engine_c,
        use_delegate=False,
        state=c_state,
        result=c_result,
        turns=3,
        started=started,
    )

    assert _seq(d_events) == _seq(c_events) == ["agent_end"]
    assert d_events[0].metadata == c_events[0].metadata
    assert d_events[0].metadata == {
        "turns": 3,
        "tool_calls": ["查询是否有号源"],
        "text_length": 2,
        "degraded": True,
        "corrective_retries": 2,
        "approval_auto_executed": True,
    }
    assert repo_d.get_task(task_d).status == repo_c.get_task(task_c).status == "SUCCEEDED"
    assert repo_d.get_execution(exec_d).status == "SUCCEEDED"
    for metrics in (metrics_d, metrics_c):
        counters = metrics.snapshot()["counters"]
        assert counters["degraded_total"] == 1
        assert counters.get("errors_total", 0) == 0
        assert metrics.snapshot()["histograms"]["request_duration_ms"]["count"] == 1


# ---------------------------------------------------------------- 各阶段语义


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: None,  # 非写操作
        lambda s: setattr(s, "approval_required", True),
    ],
)
async def test_response_gate_noop_when_not_applicable(mutate):
    engine, metrics = _make_engine()
    state = _write_unknown_state()
    mutate(state)
    if not state.approval_required:
        state.write_operation = False
    result = AgentEngineResultHolder()
    result.text = "已为您预约成功"

    events, state, result = await _collect_gate(
        engine, use_delegate=False, state=state, result=result
    )

    assert events == []
    assert result.text == "已为您预约成功"
    assert state.final_reply_text == ""
    assert metrics.snapshot()["counters"].get("response_gate_blocks", 0) == 0


async def test_response_gate_noop_when_text_is_already_curated():
    """文本已是裁决结果（UNKNOWN 固定文案）时不再重复下发。"""
    engine, metrics = _make_engine()
    state = _write_unknown_state()
    result = AgentEngineResultHolder()
    result.text = UNKNOWN_NOTICE

    events, _, _ = await _collect_gate(
        engine, use_delegate=False, state=state, result=result
    )

    assert events == []
    assert metrics.snapshot()["counters"].get("response_gate_blocks", 0) == 0


async def test_persist_failure_degrades_without_blocking():
    engine, _ = _make_engine()
    engine.conversation_store = FailingStore()
    profile = RecordingProfileService()
    engine.profile_service = profile

    events, _, result = await _collect_persist(engine, use_delegate=True)
    for _ in range(5):
        await asyncio.sleep(0)

    assert _seq(events) == ["degraded"]
    assert events[0].metadata == {"component": "memory", "error": "mongo down"}
    assert result.degraded is True
    assert profile.calls == []  # 落库失败不触发画像抽取


async def test_profile_extract_only_after_successful_save():
    engine, _ = _make_engine()
    store, profile = RecordingStore(), RecordingProfileService()
    engine.conversation_store = store
    engine.profile_service = profile

    await _collect_persist(engine, use_delegate=True)
    for _ in range(5):
        await asyncio.sleep(0)

    assert len(store.saved) == 1
    assert len(profile.calls) == 1
    user_input, messages, trace_id = profile.calls[0]
    assert user_input == "帮我预约明天呼吸内科"
    assert trace_id == "t-b3-4"
    assert _message_digest(messages) == _message_digest(store.saved[0][1])


def test_terminal_status_completed_priority_is_unchanged():
    """completed 路径沿用 B3-3 优先级：FAILED → NEEDS_REVIEW → UNKNOWN → WAITING → SUCCEEDED。"""
    state = TurnState()
    result = AgentEngineResultHolder()
    assert terminal_status("completed", result=result, state=state) == "SUCCEEDED"

    state.approval_required = True
    assert terminal_status("completed", result=result, state=state) == "WAITING_APPROVAL"

    state.record_write_result(
        "预约挂号", ToolResult.ok("x", authoritative_status="UNKNOWN")
    )
    assert terminal_status("completed", result=result, state=state) == "UNKNOWN"

    state.mark_needs_review("audit_after_failed")
    assert terminal_status("completed", result=result, state=state) == "NEEDS_REVIEW"

    result.error = "RuntimeError: boom"
    assert terminal_status("completed", result=result, state=state) == "FAILED"


def test_terminal_status_non_completed_matches_run_fallback():
    state = TurnState()
    result = AgentEngineResultHolder()
    assert terminal_status("cancelled", result=result, state=state) == "CANCELLED"
    assert terminal_status("generator_closed", result=result, state=state) == "CANCELLED"
    assert terminal_status("error", result=result, state=state) == "FAILED"

    state.record_write_result(
        "预约挂号", ToolResult.ok("x", authoritative_status="UNKNOWN")
    )
    assert terminal_status("cancelled", result=result, state=state) == "UNKNOWN"
    assert terminal_status("error", result=result, state=state) == "UNKNOWN"

    state.mark_needs_review("audit_after_failed")
    assert terminal_status("cancelled", result=result, state=state) == "NEEDS_REVIEW"
    assert terminal_status("error", result=result, state=state) == "NEEDS_REVIEW"


@pytest.mark.parametrize(
    ("outcome", "setup", "expected"),
    [
        ("completed", lambda s, r: None, "SUCCEEDED"),
        ("completed", lambda s, r: setattr(r, "error", "boom"), "FAILED"),
        ("completed", lambda s, r: s.mark_needs_review("audit_after_failed"), "NEEDS_REVIEW"),
        (
            "completed",
            lambda s, r: s.record_write_result(
                "预约挂号",
                ToolResult.ok("x", authoritative_status="UNKNOWN"),
            ),
            "UNKNOWN",
        ),
        ("completed", lambda s, r: setattr(s, "approval_required", True), "WAITING_APPROVAL"),
        ("cancelled", lambda s, r: None, "CANCELLED"),
        ("generator_closed", lambda s, r: None, "CANCELLED"),
        ("error", lambda s, r: None, "FAILED"),
        (
            "cancelled",
            lambda s, r: s.record_write_result(
                "预约挂号",
                ToolResult.ok("x", authoritative_status="UNKNOWN"),
            ),
            "UNKNOWN",
        ),
        ("error", lambda s, r: s.mark_needs_review("audit_after_failed"), "NEEDS_REVIEW"),
    ],
)
async def test_finalize_persists_expected_terminal_status(outcome, setup, expected):
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    task_id, execution_id = tracker.begin(subject_id="u1", session_id="mem-1")
    state = TurnState(task_id=task_id, execution_id=execution_id, task_tracker=tracker)
    result = AgentEngineResultHolder()
    setup(state, result)
    finalizer = RunFinalizer()

    events = [
        e
        async for e in finalizer.finalize(
            outcome,
            result=result,
            state=state,
            turns=1,
            trace_id="t-b3-4",
            started=time.monotonic(),
            metrics=MetricsCollector(),
            task_tracker=tracker,
        )
    ]

    assert repo.get_task(task_id).status == expected
    assert repo.get_execution(execution_id).status == expected
    assert tracker.final_status == expected
    assert _seq(events) == ["agent_end"]


async def test_finalize_skips_terminal_write_without_task():
    """短路分支未 begin（state.task_id 为空）→ 不写任务终态，仍发 AgentEnd。"""
    engine, _ = _make_engine()
    tracker = RecordingTracker(task_id="task-1")
    engine.task_tracker = tracker
    state = TurnState()

    events, _, _ = await _collect_finalize(engine, use_delegate=False, state=state)

    assert tracker.locks == []
    assert tracker.finished == []
    assert _seq(events) == ["agent_end"]


async def test_finalize_falls_back_to_engine_tracker_when_state_has_task_id():
    """旧装配（state 未挂 tracker 但已 begin）→ 回退到传入的 task_tracker。"""
    engine, _ = _make_engine()
    tracker = RecordingTracker(task_id="task-1")
    engine.task_tracker = tracker
    state = TurnState(task_id="task-1")

    events, _, _ = await _collect_finalize(engine, use_delegate=False, state=state)

    assert tracker.locks == ["SUCCEEDED"]
    assert tracker.finished == ["SUCCEEDED"]
    assert _seq(events) == ["agent_end"]


async def test_finalize_raises_cancelled_when_protected_persist_not_done(monkeypatch):
    """收尾落库被取消（run_sync_io_protected 返回未完成）→ 原样传播取消。"""
    from xiaozhi.runtime import run_finalizer as finalizer_module

    async def not_done(fn, *args, **kwargs):
        return (False, None)

    monkeypatch.setattr(finalizer_module, "run_sync_io_protected", not_done)

    tracker = RecordingTracker(task_id="task-1")
    state = TurnState(task_id="task-1")
    result = AgentEngineResultHolder()
    finalizer = RunFinalizer()

    with pytest.raises(asyncio.CancelledError):
        async for _ in finalizer.finalize(
            "completed",
            result=result,
            state=state,
            turns=0,
            trace_id="t-b3-4",
            started=time.monotonic(),
            metrics=MetricsCollector(),
            task_tracker=tracker,
        ):
            pass

    assert tracker.locks == ["SUCCEEDED"]  # 状态已先同步锁定
    assert tracker.finished == []  # 落库未完成，不补写


# ---------------------------------------------------------------- 引擎接线


async def test_engine_run_routes_finalization_through_run_finalizer():
    """正常路径与短路路径都经 RunFinalizer.finalize(outcome='completed') 收口。"""
    model = FakeChatModel(
        [{"chunks": ["好的"], "turn": ChatTurn(text="好的")}]
    )
    engine, metrics = make_engine(model)
    store = RecordingStore()
    engine.conversation_store = store
    recorded = []
    original = engine._run_finalizer.finalize

    async def spy(outcome, **kwargs):
        recorded.append(outcome)
        async for ev in original(outcome, **kwargs):
            yield ev

    engine._run_finalizer.finalize = spy

    # 问候短路：persist + finalize 各走一次 RunFinalizer，事件序列不变
    text, events = await collect(engine, "你好")
    assert text == GREETING_REPLY
    assert _seq(events) == ["agent_start", "text_response", "agent_end"]
    assert events[-1].metadata["turns"] == 0
    assert events[-1].metadata["text_length"] == len(GREETING_REPLY)
    assert len(store.saved) == 1
    assert len(store.saved[0][1]) == 2
    assert recorded == ["completed"]

    # 正常模型路径
    text, events = await collect(engine, "查询号源")
    assert text == "好的"
    assert _seq(events) == ["agent_start", "turn_start", "text_response", "agent_end"]
    assert events[-1].metadata["turns"] == 0  # 单轮纯文本：loop_outcome["turns"] 为 0
    assert len(store.saved) == 2
    assert recorded == ["completed", "completed"]
    assert metrics.snapshot()["counters"]["requests_total"] == 2
