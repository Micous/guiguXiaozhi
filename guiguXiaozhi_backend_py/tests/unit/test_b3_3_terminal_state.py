"""B3-3 护栏：取消/故障终态语义与 UNKNOWN 收窄。

对应《主体Agent整改-B3-调研与分批实施方案》§3.3 与整改方案 §4 规则 9：

1. 正常路径 ``_finalize`` 终态化后，``run()`` 的 finally 必须幂等 no-op；
2. 取消（CancelledError）/ 客户端断开（GeneratorExit）→ 任务 ``CANCELLED``，
   不补发 ``AgentEndEvent``、不 yield；
3. 未处理异常 → 任务 ``FAILED``；
4. 写工具在 ``execute`` 期间被取消 → 保留 STARTED 转 ``UNKNOWN``（待对账），
   只读工具取消 → ``FAILED``，不制造 phantom UNKNOWN；
5. 工具返回 ``authoritative_status="UNKNOWN"`` → 工具执行与任务都落 ``UNKNOWN``；
6. 执行后审计失败（规则 9）→ 任务 ``NEEDS_REVIEW``，结果不伪装成失败/回滚；
7. ``recover_stale`` 收窄：写工具 STARTED → UNKNOWN，只读 → INTERRUPTED
   （InMemory 与 MySQL 口径一致）；
8. ``TaskTracker.for_run()`` 并发隔离 + ``finish()`` 幂等/首次状态锁定；
9. 审批短路任务停在 ``WAITING_APPROVAL``，不被 finally 的 SUCCEEDED 覆盖；
10. Run outcome 指标：``run_completed_total`` / ``run_timeout_total`` /
    ``task_unknown_total`` / ``task_needs_review_total`` / ``tool_unknown_total``。

全部用 fake，不依赖 Ollama / Milvus / MySQL / MongoDB。
"""

from __future__ import annotations

import asyncio
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from xiaozhi.core.event import EventType  # noqa: E402
from xiaozhi.core.message import ToolCall  # noqa: E402
from xiaozhi.core.tool import ToolResult  # noqa: E402
from xiaozhi.models.ollama import ChatTurn  # noqa: E402
from xiaozhi.ops.audit import AuditWriteError  # noqa: E402
from xiaozhi.ops.metrics import MetricsCollector  # noqa: E402
from xiaozhi.repositories.task_repo import (  # noqa: E402
    AgentExecution,
    AgentTask,
    InMemoryTaskRepository,
    MySQLTaskRepository,
    ToolExecution,
    hash_args,
    new_id,
)
from xiaozhi.runtime.engine import AgentEngine, AgentEngineResultHolder  # noqa: E402
from xiaozhi.runtime.state import TurnState  # noqa: E402
from xiaozhi.runtime.task_tracker import TaskTracker  # noqa: E402
from xiaozhi.security.permissions import PermissionDecisionEngine, PermissionLevel  # noqa: E402
from xiaozhi.security.secure_executor import SecureToolExecutor  # noqa: E402
from xiaozhi.security.secure_executor import ToolCall as SecureToolCall  # noqa: E402
from tests.unit.test_engine_reliability import (  # noqa: E402
    FakeChatModel,
    collect,
    make_engine,
)
from tests.unit.test_secure_executor import RecordingTool  # noqa: E402


# ---------------------------------------------------------------- 辅助


class ScriptedExecutor:
    """返回固定 ToolResult，或抛异常/取消。"""

    def __init__(self, result=None, *, error: BaseException | None = None):
        self.result = result if result is not None else ToolResult.ok("OK")
        self.error = error
        self.calls = 0

    async def execute(self, call, tool):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.result


def _tool_turn(name: str, args=None, call_id: str = "c1") -> dict:
    return {
        "chunks": [],
        "turn": ChatTurn(
            text="",
            tool_calls=[ToolCall(id=call_id, name=name, arguments=dict(args or {}))],
        ),
    }


def _text_turn(text: str = "好的") -> dict:
    return {"chunks": [text], "turn": ChatTurn(text=text)}


def _make_tracked_engine(model, *, executor=None, repo=None):
    repo = repo or InMemoryTaskRepository()
    template = TaskTracker(repo)
    engine, metrics = make_engine(
        model, **({"executor": executor} if executor is not None else {})
    )
    engine.task_tracker = template
    return engine, metrics, repo, template


def _task_events(repo: InMemoryTaskRepository, task_id: str, event_type: str):
    return [e for e in repo.events_of(task_id) if e.event_type == event_type]


# ---------------------------------------------------------------- 取消免疫收尾写入


async def test_run_sync_io_protected_survives_cancellation():
    """收尾写入在调用方被取消后仍要在后台跑完（否则终态会丢失）。"""
    import threading
    import time

    from xiaozhi.ops.bounded_io import run_sync_io_protected

    done, value = await run_sync_io_protected(lambda: 42)
    assert (done, value) == (True, 42)

    started = threading.Event()
    finished = threading.Event()

    def slow_write():
        started.set()
        time.sleep(0.05)
        finished.set()
        return "written"

    task = asyncio.ensure_future(run_sync_io_protected(slow_write))
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.005)
    assert started.is_set()
    task.cancel()
    outcome = await task
    assert outcome == (False, None)
    for _ in range(200):
        if finished.is_set():
            break
        await asyncio.sleep(0.005)
    assert finished.is_set()


# ---------------------------------------------------------------- TaskTracker


def test_for_run_isolates_task_bindings():
    """模板只保存配置；每次 Run 派生独立绑定，task_id 与终态互不覆盖。"""
    repo = InMemoryTaskRepository()
    template = TaskTracker(repo, model_id="fake-model")

    left = template.for_run()
    right = template.for_run()
    left_task, _ = left.begin(subject_id="alice", session_id="s1")
    right_task, _ = right.begin(subject_id="bob", session_id="s2")

    assert left_task and right_task and left_task != right_task
    left.finish("SUCCEEDED")

    assert repo.get_task(left_task).status == "SUCCEEDED"
    assert repo.get_task(right_task).status == "RUNNING"
    assert right.finished is False
    assert template.finished is False
    # 兼容：旧观察方式仍能在模板上看到最近一次 begin 的 task_id
    assert template.task_id == right_task

    right.finish("CANCELLED")
    assert repo.get_task(right_task).status == "CANCELLED"
    assert repo.get_task(left_task).status == "SUCCEEDED"


def test_finish_is_idempotent_and_locks_first_status():
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    task_id, execution_id = tracker.begin(subject_id="alice", session_id="s1")

    tracker.finish("WAITING_APPROVAL")
    tracker.finish("SUCCEEDED")  # 重复调用不得覆盖首次终态

    assert tracker.finished is True
    assert tracker.final_status == "WAITING_APPROVAL"
    assert repo.get_task(task_id).status == "WAITING_APPROVAL"
    assert repo.get_execution(execution_id).status == "WAITING_APPROVAL"
    assert len(_task_events(repo, task_id, "task_finished")) == 1


def test_finish_retries_same_status_after_first_write_failure():
    class FlakyFinishRepo(InMemoryTaskRepository):
        def __init__(self):
            super().__init__()
            self.fail_next = True

        def finish_task(self, task_id, status):
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("db down")
            super().finish_task(task_id, status)

    repo = FlakyFinishRepo()
    tracker = TaskTracker(repo)
    task_id, _ = tracker.begin(subject_id="alice", session_id="s1")

    tracker.finish("NEEDS_REVIEW")
    assert tracker.finished is False
    assert tracker.final_status == "NEEDS_REVIEW"

    # 重试时保持首次锁定的状态，不被后续调用方给的 SUCCEEDED 覆盖
    tracker.finish("SUCCEEDED")
    assert tracker.finished is True
    assert tracker.final_status == "NEEDS_REVIEW"
    assert repo.get_task(task_id).status == "NEEDS_REVIEW"


def test_tool_finished_authoritative_unknown_marks_unknown_write():
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    tracker.begin(subject_id="alice", session_id="s1")

    write_exec = tracker.tool_started("c1", "预约挂号", {})
    tracker.tool_finished(
        write_exec, "预约挂号", success=False, authoritative_status="UNKNOWN"
    )
    record = repo.get_tool_execution(write_exec)
    assert record.status == "UNKNOWN"
    assert record.side_effect_committed is False
    assert tracker.has_unknown_write is True

    # 只读工具的 UNKNOWN 不改变「写副作用未核实」判定
    read_tracker = TaskTracker(InMemoryTaskRepository())
    read_tracker.begin(subject_id="alice", session_id="s1")
    read_exec = read_tracker.tool_started("c2", "查询是否有号源", {})
    read_tracker.tool_finished(
        read_exec, "查询是否有号源", success=False, authoritative_status="UNKNOWN"
    )
    assert read_tracker.has_unknown_write is False


def test_tool_unknown_marks_write_unknown():
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    tracker.begin(subject_id="alice", session_id="s1")
    exec_id = tracker.tool_started("c1", "预约挂号", {})

    tracker.tool_unknown(exec_id, "预约挂号", reason="client_cancelled")

    record = repo.get_tool_execution(exec_id)
    assert record.status == "UNKNOWN"
    assert record.side_effect_committed is False
    assert tracker.has_unknown_write is True
    assert len(_task_events(repo, tracker.task_id, "tool_unknown")) == 1


def test_mark_needs_review_sets_flag_and_event():
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    tracker.begin(subject_id="alice", session_id="s1")

    tracker.mark_needs_review("audit_after_failed")
    tracker.mark_needs_review("audit_after_failed")

    assert tracker.needs_review is True
    assert len(_task_events(repo, tracker.task_id, "needs_review")) == 2


# ---------------------------------------------------------------- 恢复扫描收窄


def test_recover_stale_splits_write_unknown_and_readonly_interrupted():
    repo = InMemoryTaskRepository()
    task = repo.create_task(
        AgentTask(task_id=new_id(), subject_id="a", session_id="s", status="RUNNING")
    )
    execution = AgentExecution(
        execution_id=new_id(),
        task_id=task.task_id,
        status="RUNNING",
        started_at="2020-01-01 00:00:00",
    )
    repo.create_execution(execution)
    write_id, read_id = new_id(), new_id()
    for exec_id, name in ((write_id, "预约挂号"), (read_id, "查询是否有号源")):
        repo.record_tool_started(
            ToolExecution(
                tool_execution_id=exec_id,
                execution_id=execution.execution_id,
                task_id=task.task_id,
                tool_call_id=f"call-{name}",
                tool_name=name,
                args_hash=hash_args({}),
                status="STARTED",
                started_at="2020-01-01 00:00:00",
            )
        )

    report = repo.recover_stale(stale_after_seconds=0)

    assert report.unknown_tool_executions == [write_id]
    assert report.interrupted_tool_executions == [read_id]
    assert report.interrupted_executions == [execution.execution_id]
    assert repo.get_tool_execution(write_id).status == "UNKNOWN"
    assert repo.get_tool_execution(read_id).status == "INTERRUPTED"
    assert repo.get_tool_execution(write_id).ended_at is not None
    assert repo.get_tool_execution(read_id).ended_at is not None
    assert report.to_dict()["interrupted_tool_executions"] == [read_id]


class _FakeCursor:
    def __init__(self, conn, dictionary=False):
        self._conn = conn
        self._rows = []

    def execute(self, sql, params=None):
        self._conn.statements.append((sql, params))
        if "FROM agent_executions" in sql:
            self._rows = [
                {
                    "execution_id": "ex-1",
                    "task_id": "t-1",
                    "started_at": "2020-01-01 00:00:00",
                }
            ]
        elif "SELECT tool_execution_id, tool_name FROM tool_executions" in sql:
            self._rows = [
                {"tool_execution_id": "tool-write", "tool_name": "预约挂号"},
                {"tool_execution_id": "tool-read", "tool_name": "查询是否有号源"},
            ]
        elif "FROM agent_tasks WHERE status='WAITING_APPROVAL'" in sql:
            self._rows = []
        else:
            self._rows = []

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakeMySQLConn:
    def __init__(self):
        self.statements = []
        self.committed = 0
        self.closed = 0

    def cursor(self, dictionary=False):
        return _FakeCursor(self, dictionary)

    def commit(self):
        self.committed += 1

    def close(self):
        self.closed += 1


def test_mysql_recover_stale_matches_inmemory_semantics():
    repo = MySQLTaskRepository("localhost", 3306, "u", "p", "db")
    conn = _FakeMySQLConn()
    repo._connect = lambda: conn

    report = repo.recover_stale(stale_after_seconds=10)

    assert report.interrupted_executions == ["ex-1"]
    assert report.unknown_tool_executions == ["tool-write"]
    assert report.interrupted_tool_executions == ["tool-read"]
    assert conn.committed == 1 and conn.closed == 1

    tool_select = [
        sql for sql, _ in conn.statements if "FROM tool_executions" in sql
    ]
    assert tool_select and "tool_name" in tool_select[0]

    tool_updates = [
        params
        for sql, params in conn.statements
        if "UPDATE tool_executions SET status=%s, ended_at=%s" in sql
    ]
    assert len(tool_updates) == 2
    by_id = {params[2]: (params[0], params[1]) for params in tool_updates}
    assert by_id["tool-write"][0] == "UNKNOWN"
    assert by_id["tool-read"][0] == "INTERRUPTED"
    assert all(ended_at for _, ended_at in by_id.values())


# ---------------------------------------------------------------- 工具层取消/审计


async def _run_tools(engine, tracker, call_name, *, args=None):
    state = TurnState()
    state.task_tracker = tracker
    result = AgentEngineResultHolder()
    response = ChatTurn(
        text="我来处理",
        tool_calls=[ToolCall(id="c1", name=call_name, arguments=dict(args or {}))],
    )
    gen = engine._tool_coordinator.execute_tools(
        response=response,
        messages=[],
        state=state,
        user_id="anonymous",
        trace_id="t-b3-3",
        result=result,
        metrics=engine.metrics,
        max_tool_calls=engine.max_tool_calls,
        tool_failure_threshold=engine.tool_failure_threshold,
        tool_registry=engine.tool_registry,
        task_tracker=tracker,
        secure_executor=engine.secure_executor,
    )
    events = [e async for e in gen]
    return events, state


async def test_write_tool_cancelled_during_execute_becomes_unknown():
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    tracker.begin(subject_id="alice", session_id="s1")
    engine, metrics = make_engine(
        FakeChatModel([_text_turn()]),
        executor=ScriptedExecutor(error=asyncio.CancelledError("client gone")),
    )

    with pytest.raises(asyncio.CancelledError):
        await _run_tools(engine, tracker, "预约挂号", args={"dept": "呼吸内科"})

    record = next(iter(repo._tool_execs.values()))
    assert record.status == "UNKNOWN"
    assert record.side_effect_committed is False
    assert tracker.has_unknown_write is True
    assert metrics.snapshot()["counters"]["tool_unknown_total"] == 1


async def test_readonly_tool_cancelled_is_failed_without_phantom_unknown():
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    tracker.begin(subject_id="alice", session_id="s1")
    engine, metrics = make_engine(
        FakeChatModel([_text_turn()]),
        executor=ScriptedExecutor(error=asyncio.CancelledError("client gone")),
    )

    with pytest.raises(asyncio.CancelledError):
        await _run_tools(engine, tracker, "查询是否有号源")

    record = next(iter(repo._tool_execs.values()))
    assert record.status == "FAILED"
    assert tracker.has_unknown_write is False
    assert metrics.snapshot()["counters"].get("tool_unknown_total", 0) == 0


async def test_cancellation_during_started_persist_marks_task_unknown(monkeypatch):
    """取消落在 try_tool_started 的 await 上：拿不到 exec_id 也要任务级 UNKNOWN。

    STARTED 记录可能已被线程写入（由恢复扫描收敛），但写工具绝不能以
    CANCELLED 收口——任务必须标记为 UNKNOWN 待对账。
    """
    from xiaozhi.runtime import tool_coordinator as coordinator_module

    real_run_sync_io = coordinator_module.run_sync_io
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    tracker.begin(subject_id="alice", session_id="s1")
    engine, metrics = make_engine(
        FakeChatModel([_text_turn()]),
        executor=ScriptedExecutor(ToolResult.ok("OK")),
    )
    state = {"raised": False}

    async def flaky_run_sync_io(fn, *args, **kwargs):
        if (
            getattr(fn, "__name__", "") == "try_tool_started"
            and not state["raised"]
        ):
            state["raised"] = True
            raise asyncio.CancelledError("cancel during STARTED persist")
        return await real_run_sync_io(fn, *args, **kwargs)

    monkeypatch.setattr(coordinator_module, "run_sync_io", flaky_run_sync_io)

    with pytest.raises(asyncio.CancelledError):
        await _run_tools(engine, tracker, "预约挂号")

    assert engine.secure_executor.calls == 0
    assert tracker.has_unknown_write is True
    assert metrics.snapshot()["counters"]["tool_unknown_total"] == 1
    assert len(_task_events(repo, tracker.task_id, "write_unknown")) == 1


async def test_cancellation_during_started_persist_readonly_no_phantom_unknown(
    monkeypatch,
):
    from xiaozhi.runtime import tool_coordinator as coordinator_module

    real_run_sync_io = coordinator_module.run_sync_io
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    tracker.begin(subject_id="alice", session_id="s1")
    engine, metrics = make_engine(
        FakeChatModel([_text_turn()]),
        executor=ScriptedExecutor(ToolResult.ok("OK")),
    )
    state = {"raised": False}

    async def flaky_run_sync_io(fn, *args, **kwargs):
        if (
            getattr(fn, "__name__", "") == "try_tool_started"
            and not state["raised"]
        ):
            state["raised"] = True
            raise asyncio.CancelledError("cancel during STARTED persist")
        return await real_run_sync_io(fn, *args, **kwargs)

    monkeypatch.setattr(coordinator_module, "run_sync_io", flaky_run_sync_io)

    with pytest.raises(asyncio.CancelledError):
        await _run_tools(engine, tracker, "查询是否有号源")

    assert tracker.has_unknown_write is False
    assert metrics.snapshot()["counters"].get("tool_unknown_total", 0) == 0
    assert repo._tool_execs == {}


async def test_cancellation_during_terminal_persist_does_not_leave_started(
    monkeypatch,
):
    """真机复现：取消恰落在 tool_finished 的 await 上，绝不能留下 STARTED。

    执行已返回 → 结果已知：按真实结果补落终态（写工具成功即 committed）。
    """
    from xiaozhi.runtime import tool_coordinator as coordinator_module

    real_run_sync_io = coordinator_module.run_sync_io

    for result, expected_status in (
        (ToolResult.ok("已挂号成功"), "SUCCEEDED"),
        (
            ToolResult.ok("结果未知", authoritative_status="UNKNOWN"),
            "UNKNOWN",
        ),
    ):
        repo = InMemoryTaskRepository()
        tracker = TaskTracker(repo)
        tracker.begin(subject_id="alice", session_id="s1")
        engine, metrics = make_engine(
            FakeChatModel([_text_turn()]), executor=ScriptedExecutor(result)
        )
        state = {"raised": False}

        async def flaky_run_sync_io(fn, *args, **kwargs):
            if (
                getattr(fn, "__name__", "") == "tool_finished"
                and not state["raised"]
            ):
                state["raised"] = True
                raise asyncio.CancelledError("cancel during terminal persist")
            return await real_run_sync_io(fn, *args, **kwargs)

        monkeypatch.setattr(coordinator_module, "run_sync_io", flaky_run_sync_io)

        with pytest.raises(asyncio.CancelledError):
            await _run_tools(engine, tracker, "预约挂号")

        record = next(iter(repo._tool_execs.values()))
        assert record.status == expected_status
        assert record.status != "STARTED"
        assert record.ended_at is not None
        if expected_status == "SUCCEEDED":
            assert record.side_effect_committed is True
            assert tracker.has_unknown_write is False
        else:
            assert tracker.has_unknown_write is True
            assert metrics.snapshot()["counters"]["tool_unknown_total"] == 1


async def test_authoritative_unknown_marks_tool_state_and_metric():
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    tracker.begin(subject_id="alice", session_id="s1")
    engine, metrics = make_engine(
        FakeChatModel([_text_turn()]),
        executor=ScriptedExecutor(
            ToolResult.ok("结果未知，请核实", authoritative_status="UNKNOWN")
        ),
    )

    events, state = await _run_tools(engine, tracker, "预约挂号")

    record = next(iter(repo._tool_execs.values()))
    assert record.status == "UNKNOWN"
    assert state.has_unknown_write is True
    assert metrics.snapshot()["counters"]["tool_unknown_total"] == 1
    assert [e.event_type.value for e in events] == ["tool_execute", "tool_result"]


async def test_audit_after_failed_marks_needs_review_and_keeps_result():
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    tracker.begin(subject_id="alice", session_id="s1")
    engine, _ = make_engine(
        FakeChatModel([_text_turn()]),
        executor=ScriptedExecutor(
            ToolResult.ok("已挂号成功", audit_after_failed=True)
        ),
    )

    events, state = await _run_tools(engine, tracker, "预约挂号")

    # 不假装回滚/失败：结果照常成功返回，但任务标记待核查
    assert events[1].metadata["is_error"] is False
    assert state.needs_review is True
    assert state.needs_review_reasons == ["audit_after_failed"]
    assert tracker.needs_review is True
    record = next(iter(repo._tool_execs.values()))
    assert record.status == "SUCCEEDED"
    assert record.side_effect_committed is True
    assert len(_task_events(repo, tracker.task_id, "needs_review")) == 1


class _FailAfterAuditLogger:
    """执行前审计成功、执行后审计失败（副作用已发生）。"""

    def __init__(self):
        self.calls = []

    def record(self, event_type, **fields):
        self.calls.append(event_type)
        if event_type == "tool_execution":
            raise AuditWriteError("audit disk full")
        return {}


async def test_secure_executor_audit_after_failure_sets_metadata_and_counter():
    metrics = MetricsCollector()
    audit = _FailAfterAuditLogger()
    executor = SecureToolExecutor(
        PermissionDecisionEngine(policies={"测试工具": PermissionLevel.AUTO}),
        no_ui_policy="deny",
        audit_logger=audit,
        metrics=metrics,
    )
    tool = RecordingTool()
    future_date = (date.today() + timedelta(days=7)).isoformat()

    result = await executor.execute(
        SecureToolCall(
            tool_name="测试工具",
            args={"username": "王新勃", "date": future_date},
            trace_id="t-audit",
        ),
        tool,
    )

    assert tool.call_count == 1  # 副作用已经发生
    assert result.success is True
    assert result.metadata.get("audit_after_failed") is True
    assert audit.calls == ["permission_decision", "tool_execution"]
    assert metrics.snapshot()["counters"]["audit_after_failed_total"] == 1


# ---------------------------------------------------------------- 引擎级终态


async def test_completed_run_finalizes_task_once():
    engine, metrics, repo, template = _make_tracked_engine(
        FakeChatModel([_text_turn("好的")])
    )

    text, events = await collect(engine, "查询号源")

    assert "好的" in text
    assert events[-1].event_type == EventType.AGENT_END
    task_id = template.task_id
    assert task_id and repo.get_task(task_id).status == "SUCCEEDED"
    execution = next(iter(repo._executions.values()))
    assert execution.task_id == task_id and execution.status == "SUCCEEDED"
    # finally 幂等：正常路径只写一次 task_finished
    assert len(_task_events(repo, task_id, "task_finished")) == 1
    counters = metrics.snapshot()["counters"]
    assert counters["run_completed_total"] == 1
    assert counters["run_finished_total"] == 1
    assert counters.get("task_unknown_total", 0) == 0
    assert counters.get("task_needs_review_total", 0) == 0


async def test_cancelled_run_finalizes_task_cancelled_without_agent_end():
    engine, metrics, repo, template = _make_tracked_engine(
        FakeChatModel([{"error": asyncio.CancelledError("client gone")}])
    )
    events = []
    gen = engine.run("memory-1", "查询号源")
    with pytest.raises(asyncio.CancelledError):
        async for event in gen:
            events.append(event)

    task_id = template.task_id
    assert task_id and repo.get_task(task_id).status == "CANCELLED"
    execution = next(iter(repo._executions.values()))
    assert execution.status == "CANCELLED"
    assert all(e.event_type != EventType.AGENT_END for e in events)
    counters = metrics.snapshot()["counters"]
    assert counters["run_cancelled_total"] == 1
    assert counters["run_finished_total"] == 1
    assert counters.get("run_completed_total", 0) == 0


async def test_generator_close_finalizes_task_cancelled():
    engine, metrics, repo, template = _make_tracked_engine(
        FakeChatModel([{"chunks": ["第一段", "第二段"], "turn": ChatTurn(text="第一段第二段")}])
    )
    gen = engine.run("memory-1", "查询号源")
    first = await gen.__anext__()
    assert first.event_type == EventType.AGENT_START
    while True:
        event = await gen.__anext__()
        if event.event_type == EventType.TEXT_RESPONSE:
            break
    await gen.aclose()

    task_id = template.task_id
    assert task_id and repo.get_task(task_id).status == "CANCELLED"
    counters = metrics.snapshot()["counters"]
    assert counters["run_generator_closed_total"] == 1
    assert counters["run_finished_total"] == 1
    assert counters.get("run_completed_total", 0) == 0


async def test_unhandled_exception_finalizes_task_failed():
    engine, metrics, repo, template = _make_tracked_engine(
        FakeChatModel([_text_turn("好的")])
    )

    async def boom_loop(**kwargs):
        raise RuntimeError("loop boom")
        yield  # pragma: no cover

    engine._run_loop = boom_loop

    with pytest.raises(RuntimeError, match="loop boom"):
        await collect(engine, "查询号源")

    task_id = template.task_id
    assert task_id and repo.get_task(task_id).status == "FAILED"
    execution = next(iter(repo._executions.values()))
    assert execution.status == "FAILED"
    counters = metrics.snapshot()["counters"]
    assert counters["run_unhandled_error_total"] == 1
    assert counters.get("run_completed_total", 0) == 0


async def test_model_error_finalizes_task_failed():
    engine, metrics, repo, template = _make_tracked_engine(
        FakeChatModel([{"error": RuntimeError("model boom")}])
    )

    await collect(engine, "查询号源")

    task_id = template.task_id
    assert task_id and repo.get_task(task_id).status == "FAILED"
    assert metrics.snapshot()["counters"]["errors_total"] == 1


async def test_write_unknown_during_run_finalizes_task_unknown():
    executor = ScriptedExecutor(
        ToolResult.ok("结果未知，请核实", authoritative_status="UNKNOWN")
    )
    engine, metrics, repo, template = _make_tracked_engine(
        FakeChatModel([_tool_turn("预约挂号"), _text_turn("请稍后核实")]),
        executor=executor,
    )

    await collect(engine, "帮我预约挂号")

    task_id = template.task_id
    assert task_id and repo.get_task(task_id).status == "UNKNOWN"
    counters = metrics.snapshot()["counters"]
    assert counters["task_unknown_total"] == 1
    assert counters["tool_unknown_total"] == 1


async def test_audit_after_failed_during_run_finalizes_task_needs_review():
    executor = ScriptedExecutor(ToolResult.ok("已挂号成功", audit_after_failed=True))
    engine, metrics, repo, template = _make_tracked_engine(
        FakeChatModel([_tool_turn("预约挂号"), _text_turn("已完成")]),
        executor=executor,
    )

    await collect(engine, "帮我预约挂号")

    task_id = template.task_id
    assert task_id and repo.get_task(task_id).status == "NEEDS_REVIEW"
    counters = metrics.snapshot()["counters"]
    assert counters["task_needs_review_total"] == 1
    assert counters.get("task_unknown_total", 0) == 0


async def test_approval_short_circuit_task_stays_waiting_approval():
    executor = ScriptedExecutor(
        ToolResult.ok("请确认是否预约", approval={"message": "请确认是否预约", "token": "t-1"})
    )
    engine, metrics, repo, template = _make_tracked_engine(
        FakeChatModel([_tool_turn("预约挂号"), _text_turn("不会被调用")]),
        executor=executor,
    )

    await collect(engine, "帮我预约挂号")

    task_id = template.task_id
    assert task_id and repo.get_task(task_id).status == "WAITING_APPROVAL"
    # 首次终态锁定：finally 不得覆盖为 SUCCEEDED
    assert len(_task_events(repo, task_id, "task_finished")) == 1
    counters = metrics.snapshot()["counters"]
    assert counters.get("task_unknown_total", 0) == 0
    assert counters.get("task_needs_review_total", 0) == 0


async def test_time_budget_exceeded_counts_timeout_metric():
    class SlowModel:
        model = "slow-model"

        async def stream_chat(self, messages, tools=None, result_holder=None):
            await asyncio.sleep(0.01)
            yield "迟到的回答"
            if result_holder is not None:
                result_holder["turn"] = ChatTurn(text="迟到的回答")

    engine, metrics, repo, template = _make_tracked_engine(SlowModel())
    engine.request_timeout = 0.001

    await collect(engine, "查询号源")

    counters = metrics.snapshot()["counters"]
    assert counters["run_timeout_total"] == 1
    assert counters["run_finished_total"] == 1
    assert repo.get_task(template.task_id).status in (
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
        "UNKNOWN",
        "NEEDS_REVIEW",
    )


async def test_concurrent_runs_have_isolated_task_bindings():
    engine, _metrics, repo, template = _make_tracked_engine(
        FakeChatModel([_text_turn("第一次回答"), _text_turn("第二次回答")])
    )

    first, second = await asyncio.gather(
        collect(engine, "查询号源"), collect(engine, "查询号源")
    )

    assert all(events[-1].event_type == EventType.AGENT_END for _, events in (first, second))
    assert len(repo._tasks) == 2
    task_ids = {t.task_id for t in repo._tasks.values()}
    assert len(task_ids) == 2
    assert all(t.status == "SUCCEEDED" for t in repo._tasks.values())
    execution_task_ids = {e.task_id for e in repo._executions.values()}
    assert execution_task_ids == task_ids
    assert template.task_id in task_ids
