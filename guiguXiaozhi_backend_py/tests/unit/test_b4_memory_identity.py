"""B4 护栏：Message ID / Turn ID / revision-CAS 与 Memory 并发一致性。

对应《主体Agent生产化架构最终整改方案》Phase 2 与批次表 B4 行，重点钉住：

1. 消息身份：``run_id`` / ``turn_id`` / ``sequence`` 序列化往返与旧文档兼容；
2. 去重语义：只按 ``message_id`` 判等 —— 连续两条内容完全相同的用户消息
   都必须保存；同一 Turn 重放不重复写、revision 不变；
3. 并发一致：同一会话的 CAS 冲突重读合并（按 ``message_id``）、无丢失、
   无乱序、tool call 与 tool result 不错配；序号会话内单调递增；
4. revision / CAS：读取返回明确版本；冲突重试耗尽时 strict 抛
   ``ConcurrentWriteConflict``、非 strict 返回 ``persisted=False``；
5. MemoryService：读历史带 revision 与未完成 Turn 识别（不伪造回复）；
   保存结果能确认是否已持久化；"记忆未保存"是 memory 降级事件，不是
   业务写操作未知（任务终态仍 SUCCEEDED）；
6. Persister 为同一 Turn 生成确定性 ``message_id``，不同 Turn 即使内容
   相同身份也不同；历史消息不重新编号；
7. 引擎贯穿 run_id / turn_id（正常路径、问候短路、医疗安全短路均落库）。

全部用 fake / InMemory / File / 假 Mongo collection，不依赖外部服务。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from xiaozhi.core.message import Message, MessageType, Role, ToolCall  # noqa: E402
from xiaozhi.memory.service import (  # noqa: E402
    MemoryService,
    find_incomplete_turn_ids,
    new_turn_id,
)
from xiaozhi.memory.store import (  # noqa: E402
    ConcurrentWriteConflict,
    FileConversationStore,
    InMemoryConversationStore,
    MongoConversationStore,
    SaveResult,
)
from xiaozhi.models.ollama import ChatTurn  # noqa: E402
from xiaozhi.repositories.task_repo import InMemoryTaskRepository  # noqa: E402
from xiaozhi.runtime.intent import GREETING_REPLY  # noqa: E402
from xiaozhi.runtime.persister import ConversationPersister  # noqa: E402
from xiaozhi.runtime.state import TurnState  # noqa: E402
from xiaozhi.runtime.task_tracker import TaskTracker  # noqa: E402
from tests.unit.test_engine_reliability import (  # noqa: E402
    FakeChatModel,
    FakeStore,
    collect,
    make_engine,
)
from tests.unit.test_phase5_storage_and_task import _FakeMongoCollection  # noqa: E402


# ---------------------------------------------------------------- 辅助


def _text_model(text: str = "好的"):
    return FakeChatModel([{"chunks": [text], "turn": ChatTurn(text=text)}])


def _turn_user(turn_id: str, text: str, *, run_id: str = "run-test") -> Message:
    return Message(
        role=Role.USER,
        content=text,
        message_id=f"{turn_id}:user",
        run_id=run_id,
        turn_id=turn_id,
    )


def _turn_assistant(turn_id: str, text: str, *, run_id: str = "run-test") -> Message:
    return Message(
        role=Role.ASSISTANT,
        content=text,
        message_id=f"{turn_id}:assistant:final",
        run_id=run_id,
        turn_id=turn_id,
    )


def _mongo_store_pair(collection, *, strict: bool = True):
    a = MongoConversationStore("mongodb://fake", strict=strict)
    b = MongoConversationStore("mongodb://fake", strict=strict)
    a._db = lambda: collection
    b._db = lambda: collection
    return a, b


class _NotPersistedStore:
    async def load(self, memory_id, limit=20):
        return []

    async def save(self, memory_id, messages):
        return SaveResult(
            persisted=False,
            revision=0,
            conflict=True,
            reason="concurrent_write_conflict",
        )

    async def close(self):
        return None


class _RecordingProfileService:
    def __init__(self):
        self.calls = []

    async def maybe_extract(self, user_input, messages, *, trace_id=""):
        self.calls.append((user_input, list(messages), trace_id))


# ---------------------------------------------------------------- 消息身份


def test_message_roundtrip_preserves_identity_fields():
    message = Message(
        role=Role.USER,
        content="你好",
        message_id="turn-1:user",
        run_id="run-1",
        turn_id="turn-1",
        sequence=7,
    )
    restored = Message.from_dict(message.to_dict())
    assert restored.message_id == "turn-1:user"
    assert restored.run_id == "run-1"
    assert restored.turn_id == "turn-1"
    assert restored.sequence == 7
    safe = Message.from_dict_safe(message.to_dict())
    assert safe is not None and safe.sequence == 7 and safe.turn_id == "turn-1"


def test_message_from_legacy_dict_defaults_identity_to_none():
    """旧文档没有 run_id / turn_id / sequence 字段 → 反序列化为 None，不报错。"""
    legacy = {"role": "user", "content": "旧消息", "message_id": "old-1"}
    restored = Message.from_dict(legacy)
    assert restored.run_id is None
    assert restored.turn_id is None
    assert restored.sequence is None
    safe = Message.from_dict_safe(legacy)
    assert safe is not None and safe.sequence is None


def test_message_from_dict_safe_tolerates_bad_sequence():
    assert Message.from_dict_safe({"role": "user", "sequence": "abc"}).sequence is None
    assert Message.from_dict_safe({"role": "user", "sequence": True}).sequence is None
    assert Message.from_dict_safe({"role": "user", "sequence": "9"}).sequence == 9


# ---------------------------------------------------------------- 去重与序号


async def test_identical_content_with_distinct_message_ids_are_both_kept():
    """连续两条内容完全相同的用户消息都必须保存（只按 message_id 判等）。"""
    store = InMemoryConversationStore()
    await store.save("s1", [Message.user("你好")])
    await store.save("s1", [Message.user("你好")])

    messages, revision = await store.load_with_revision("s1", limit=100)
    assert [m.content for m in messages] == ["你好", "你好"]
    assert messages[0].message_id != messages[1].message_id
    assert [m.sequence for m in messages] == [1, 2]
    assert revision == 2


async def test_save_assigns_monotonic_sequence_and_keeps_existing():
    store = InMemoryConversationStore()
    m1, m2, m3 = Message.user("一"), Message.user("二"), Message.user("三")
    first = await store.save("s1", [m1, m2])
    second = await store.save("s1", [m2, m3])  # m2 重放，m3 新增

    assert first.persisted and first.revision == 1
    assert second.persisted and second.revision == 2
    messages, revision = await store.load_with_revision("s1", limit=100)
    assert [m.content for m in messages] == ["一", "二", "三"]
    assert [m.sequence for m in messages] == [1, 2, 3]
    assert revision == 2


async def test_save_replay_same_messages_is_idempotent_and_does_not_write():
    store = InMemoryConversationStore()
    calls = {"n": 0}
    real_write = store._write_cas

    async def counting_write(memory_id, messages, expected_revision):
        calls["n"] += 1
        return await real_write(memory_id, messages, expected_revision)

    store._write_cas = counting_write
    messages = [_turn_user("turn-1", "你好"), _turn_assistant("turn-1", "好的")]

    first = await store.save("s1", messages)
    second = await store.save("s1", messages)  # 同一 Turn 重放

    assert first.revision == second.revision == 1
    assert calls["n"] == 1, "重放不应产生写入"
    stored, revision = await store.load_with_revision("s1", limit=100)
    assert [m.message_id for m in stored] == [
        "turn-1:user",
        "turn-1:assistant:final",
    ]
    assert revision == 1


async def test_append_is_idempotent_by_message_id():
    store = InMemoryConversationStore()
    message = Message.user("只追加一次")
    await store.append("s1", message)
    await store.append("s1", message)
    stored, revision = await store.load_with_revision("s1", limit=100)
    assert len(stored) == 1
    assert revision == 1


async def test_concurrent_appends_preserve_all_and_unique_sequences():
    store = InMemoryConversationStore()

    async def append_one(index: int) -> None:
        await store.append("s1", Message.user(f"消息{index}"))

    await asyncio.gather(*(append_one(i) for i in range(20)))
    messages, revision = await store.load_with_revision("s1", limit=100)
    assert len(messages) == 20
    assert revision == 20
    assert [m.sequence for m in messages] == list(range(1, 21))


async def test_save_trims_to_max_messages_keeping_latest_sequences():
    store = InMemoryConversationStore(max_messages=4)
    messages = [Message.user(f"第{i}条") for i in range(6)]
    await store.save("s1", messages)
    stored, _ = await store.load_with_revision("s1", limit=100)
    assert [m.content for m in stored] == ["第2条", "第3条", "第4条", "第5条"]
    assert [m.sequence for m in stored] == [3, 4, 5, 6]


# ---------------------------------------------------------------- CAS / 并发


async def test_two_store_instances_racing_same_session_no_loss_no_reorder():
    """两个实例同时写同一会话：过期快照冲突 → 重读按 message_id 合并 → 无丢失、无错配。"""
    collection = _FakeMongoCollection()
    store_a, store_b = _mongo_store_pair(collection)

    turn_b = [
        _turn_user("turn-b", "呼吸内科有号吗"),
        Message(
            role=Role.ASSISTANT,
            content="我查一下",
            message_id="turn-b:assistant:tools",
            run_id="run-test",
            turn_id="turn-b",
            tool_calls=[ToolCall(id="cb", name="查询是否有号源", arguments={})],
        ),
        Message(
            role=Role.TOOL,
            content="上午有号",
            type=MessageType.TOOL_RESULT,
            message_id="turn-b:tool:cb",
            run_id="run-test",
            turn_id="turn-b",
            tool_call_id="cb",
            tool_name="查询是否有号源",
        ),
        _turn_assistant("turn-b", "呼吸内科上午有号"),
    ]
    turn_a = [_turn_user("turn-a", "你好"), _turn_assistant("turn-a", "您好")]

    # B 先成功写入（revision 1）
    result_b = await store_b.save("s1", turn_b)
    assert result_b.persisted and result_b.revision == 1

    # A 的第一次读发生在 B 写入之前（过期快照：空历史 + revision 0）
    real_load = store_a.load_with_revision
    state = {"first": True}

    async def stale_first_load(memory_id, limit=20):
        if state["first"]:
            state["first"] = False
            return [], 0
        return await real_load(memory_id, limit=limit)

    store_a.load_with_revision = stale_first_load
    result_a = await store_a.save("s1", turn_a)
    assert result_a.persisted and result_a.revision == 2

    stored, revision = await store_a.load_with_revision("s1", limit=100)
    assert revision == 2
    assert [m.message_id for m in stored] == [
        "turn-b:user",
        "turn-b:assistant:tools",
        "turn-b:tool:cb",
        "turn-b:assistant:final",
        "turn-a:user",
        "turn-a:assistant:final",
    ]
    # 无乱序：每轮 Turn 内消息连续；tool call 与 tool result 配对紧随其后
    assert stored[1].tool_calls[0].id == stored[2].tool_call_id == "cb"
    assert [m.turn_id for m in stored] == ["turn-b"] * 4 + ["turn-a"] * 2
    assert [m.sequence for m in stored] == [1, 2, 3, 4, 5, 6]


async def test_mongo_strict_cas_exhausted_raises_conflict():
    collection = _FakeMongoCollection()
    store, _ = _mongo_store_pair(collection, strict=True)

    async def always_conflict(memory_id, messages, expected_revision):
        return False

    store._write_cas = always_conflict
    with pytest.raises(ConcurrentWriteConflict):
        await store.save("s1", [Message.user("写不进去")])


async def test_mongo_non_strict_cas_exhausted_returns_not_persisted():
    collection = _FakeMongoCollection()
    store, _ = _mongo_store_pair(collection, strict=False)

    async def always_conflict(memory_id, messages, expected_revision):
        return False

    store._write_cas = always_conflict
    result = await store.save("s1", [Message.user("写不进去")])
    assert result.persisted is False
    assert result.conflict is True
    assert result.reason == "concurrent_write_conflict"


async def test_inmemory_clear_resets_revision():
    store = InMemoryConversationStore()
    await store.save("s1", [Message.user("一")])
    await store.clear("s1")
    messages, revision = await store.load_with_revision("s1")
    assert messages == [] and revision == 0
    after = await store.save("s1", [Message.user("二")])
    assert after.revision == 1


# ---------------------------------------------------------------- File 存储


async def test_file_store_revision_and_legacy_list_format():
    directory = ROOT / "tests" / "_tmp_b4_file_store"
    directory.mkdir(parents=True, exist_ok=True)
    store = FileConversationStore(str(directory))
    # 旧格式：纯消息列表（无 revision 字段）
    legacy_path = store._path("legacy")
    legacy_path.write_text(
        json.dumps([Message.user("旧消息").to_dict()], ensure_ascii=False),
        encoding="utf-8",
    )
    try:
        messages, revision = await store.load_with_revision("legacy", limit=100)
        assert [m.content for m in messages] == ["旧消息"]
        assert revision == 0

        new_message = Message.user("新消息")
        first = await store.save("legacy", [new_message])
        assert first.persisted and first.revision == 1
        raw = json.loads(legacy_path.read_text(encoding="utf-8"))
        assert raw["revision"] == 1
        assert [item["content"] for item in raw["messages"]] == ["旧消息", "新消息"]
        assert [item["sequence"] for item in raw["messages"]] == [1, 2]

        # 同一 message_id 重放不写
        replay = await store.save("legacy", [new_message])
        assert replay.revision == 1
        stored, revision = await store.load_with_revision("legacy", limit=100)
        assert len(stored) == 2 and revision == 1
    finally:
        if legacy_path.exists():
            legacy_path.unlink()


# ---------------------------------------------------------------- MemoryService


def test_new_turn_id_is_unique_and_prefixed():
    a, b = new_turn_id(), new_turn_id()
    assert a.startswith("turn-") and b.startswith("turn-")
    assert a != b


def test_find_incomplete_turn_ids_rules():
    u = lambda t: _turn_user(t, "问")  # noqa: E731
    a = lambda t: _turn_assistant(t, "答")  # noqa: E731
    tools = lambda t: Message(  # noqa: E731
        role=Role.ASSISTANT,
        content="我查一下",
        message_id=f"{t}:assistant:tools",
        turn_id=t,
        tool_calls=[ToolCall(id=f"c-{t}", name="查询是否有号源", arguments={})],
    )
    tool = lambda t: Message(  # noqa: E731
        role=Role.TOOL,
        content="结果",
        message_id=f"{t}:tool:c-{t}",
        turn_id=t,
        tool_call_id=f"c-{t}",
        tool_name="查询是否有号源",
    )

    assert find_incomplete_turn_ids([u("t1")]) == ("t1",)
    assert find_incomplete_turn_ids([u("t1"), a("t1")]) == ()
    assert find_incomplete_turn_ids([u("t1"), tools("t1"), tool("t1")]) == ()
    assert find_incomplete_turn_ids([u("t1"), tools("t1")]) == ("t1",)
    assert find_incomplete_turn_ids([a("t1")]) == ("t1",)
    # 旧消息（无 turn_id）不参与判断
    assert find_incomplete_turn_ids([Message.user("旧")]) == ()
    # 按出现顺序返回
    assert find_incomplete_turn_ids([u("t2"), u("t1")]) == ("t2", "t1")


async def test_load_history_returns_revision_and_flags_incomplete_turn():
    store = InMemoryConversationStore()
    orphan = _turn_user("turn-orphan", "上一轮没答完")
    await store.save("s1", [orphan])

    loaded = await MemoryService().load_history(store, "s1", limit=20)
    assert loaded.revision == 1
    assert [m.content for m in loaded.messages] == ["上一轮没答完"]
    assert loaded.incomplete_turn_ids == ("turn-orphan",)
    # 历史是不可变事实：不删改、不伪造 assistant
    assert all(m.role == Role.USER for m in loaded.messages)


async def test_load_history_complete_turn_has_no_incomplete_ids():
    store = InMemoryConversationStore()
    await store.save(
        "s1",
        [_turn_user("turn-1", "你好"), _turn_assistant("turn-1", "您好")],
    )
    loaded = await MemoryService().load_history(store, "s1", limit=20)
    assert loaded.revision == 1
    assert loaded.incomplete_turn_ids == ()
    assert len(loaded.messages) == 2


async def test_load_history_handles_legacy_store_without_revision():
    loaded = await MemoryService().load_history(FakeStore(), "s1", limit=20)
    assert loaded.messages == []
    assert loaded.revision == 0
    assert loaded.incomplete_turn_ids == ()


async def test_persist_turn_translates_store_results():
    service = MemoryService()
    state = TurnState(turn_id="turn-p", run_id="run-p")
    state.set_final_reply("好的")
    messages = ConversationPersister().build([], "查询号源", state, [])

    in_memory = InMemoryConversationStore()
    outcome = await service.persist_turn(in_memory, "s1", messages, turn_id="turn-p")
    assert outcome.persisted is True and outcome.revision == 1

    conflict = await service.persist_turn(
        _NotPersistedStore(), "s1", messages, turn_id="turn-p"
    )
    assert conflict.persisted is False
    assert conflict.conflict is True
    assert conflict.reason == "concurrent_write_conflict"

    legacy = await service.persist_turn(FakeStore(), "s1", messages)
    assert legacy.persisted is True and legacy.revision == 0


# ---------------------------------------------------------------- Persister 身份


def test_persister_generates_stable_message_ids_for_same_turn():
    state = TurnState(turn_id="turn-t1", run_id="run-r1")
    state.set_narration("好的，我马上为您查询。")
    state.set_final_reply("呼吸内科上午已约满。")
    call = ToolCall(id="c1", name="查询是否有号源", arguments={})
    state.add_tool_result(Message.tool_result("上午约满", "c1", "查询是否有号源"))

    persister = ConversationPersister()
    first = persister.build([], "查号源", state, [call])
    second = persister.build([], "查号源", state, [call])

    expected_ids = [
        "turn-t1:user",
        "turn-t1:assistant:tools",
        "turn-t1:tool:c1",
        "turn-t1:assistant:final",
    ]
    assert [m.message_id for m in first] == expected_ids
    assert [m.message_id for m in second] == expected_ids
    assert all(m.turn_id == "turn-t1" and m.run_id == "run-r1" for m in first)


def test_persister_different_turns_same_content_get_distinct_ids():
    def build(turn_id):
        state = TurnState(turn_id=turn_id, run_id="run-r1")
        state.set_final_reply("好的")
        return ConversationPersister().build([], "你好", state, [])

    first = build("turn-a")
    second = build("turn-b")
    assert [m.content for m in first] == [m.content for m in second] == ["你好", "好的"]
    assert {m.message_id for m in first}.isdisjoint({m.message_id for m in second})


def test_persister_without_turn_id_keeps_random_ids():
    state = TurnState()
    state.set_final_reply("好的")
    persister = ConversationPersister()
    first = persister.build([], "你好", state, [])
    second = persister.build([], "你好", state, [])
    assert first[0].message_id != second[0].message_id
    assert first[0].turn_id is None and first[0].run_id is None


def test_persister_history_is_not_renumbered():
    history = [
        Message(
            role=Role.USER,
            content="旧消息",
            message_id="old-1",
            turn_id="turn-old",
            run_id="run-old",
            sequence=1,
        )
    ]
    state = TurnState(turn_id="turn-new", run_id="run-new")
    state.set_final_reply("新回答")
    messages = ConversationPersister().build(history, "新问题", state, [])

    assert messages[0].message_id == "old-1"
    assert messages[0].turn_id == "turn-old"
    assert messages[0].sequence == 1
    assert [m.message_id for m in messages[1:]] == [
        "turn-new:user",
        "turn-new:assistant:final",
    ]
    assert messages[1].sequence is None  # 序号由存储层写入时分配


# ---------------------------------------------------------------- 引擎贯穿


async def test_engine_run_stamps_turn_identity_and_sequence():
    store = InMemoryConversationStore()
    engine, metrics = make_engine(_text_model("好的"), store=store)

    text, events = await collect(engine, "查询号源")
    assert text == "好的"
    assert [e.event_type.value for e in events][-1] == "agent_end"

    messages, revision = await store.load_with_revision("memory-1", limit=100)
    assert [m.role for m in messages] == [Role.USER, Role.ASSISTANT]
    turn_id = messages[0].turn_id
    assert turn_id and turn_id.startswith("turn-")
    assert messages[1].turn_id == turn_id
    assert messages[0].run_id and messages[0].run_id.startswith("run-")
    assert messages[1].run_id == messages[0].run_id
    assert messages[0].message_id == f"{turn_id}:user"
    assert messages[1].message_id == f"{turn_id}:assistant:final"
    assert [m.sequence for m in messages] == [1, 2]
    assert revision == 1


async def test_two_runs_with_identical_content_are_both_persisted():
    """验收：连续两条内容完全相同的用户消息都必须保存（两个 Turn 不合并）。"""
    store = InMemoryConversationStore()
    engine, _ = make_engine(FakeChatModel([]), store=store)

    await collect(engine, "你好")
    await collect(engine, "你好")

    messages, revision = await store.load_with_revision("memory-1", limit=100)
    assert [m.content for m in messages] == [
        "你好",
        GREETING_REPLY,
        "你好",
        GREETING_REPLY,
    ]
    turn_ids = [m.turn_id for m in messages]
    assert len(set(turn_ids)) == 2
    assert turn_ids[0] == turn_ids[1] and turn_ids[2] == turn_ids[3]
    assert turn_ids[0] != turn_ids[2]
    assert [m.sequence for m in messages] == [1, 2, 3, 4]
    assert revision == 2


async def test_greeting_short_circuit_messages_carry_turn_identity():
    store = InMemoryConversationStore()
    engine, _ = make_engine(FakeChatModel([]), store=store)

    text, _ = await collect(engine, "你好")
    assert text == GREETING_REPLY
    messages, _ = await store.load_with_revision("memory-1", limit=100)
    assert len(messages) == 2
    turn_id = messages[0].turn_id
    assert turn_id and messages[1].turn_id == turn_id
    assert messages[0].message_id == f"{turn_id}:user"
    assert messages[1].message_id == f"{turn_id}:assistant:final"
    assert all(m.run_id for m in messages)


async def test_medical_safety_short_circuit_carries_turn_identity():
    store = InMemoryConversationStore()
    engine, _ = make_engine(FakeChatModel([]), store=store)

    await collect(engine, "我父亲胸痛晕倒了")
    messages, _ = await store.load_with_revision("memory-1", limit=100)
    assert len(messages) == 2
    assert messages[0].role == Role.USER and messages[1].role == Role.ASSISTANT
    assert messages[0].turn_id == messages[1].turn_id
    assert messages[0].message_id.endswith(":user")
    assert messages[1].message_id.endswith(":assistant:final")
    assert [m.sequence for m in messages] == [1, 2]


async def test_engine_load_history_counts_incomplete_turns():
    store = InMemoryConversationStore()
    orphan = _turn_user("turn-orphan", "上一轮没答完")
    await store.save("memory-1", [orphan])
    engine, metrics = make_engine(FakeChatModel([]), store=store)

    history = await engine._load_history("memory-1", "trace-b4")
    assert [m.content for m in history] == ["上一轮没答完"]
    assert metrics.snapshot()["counters"]["memory_incomplete_turn_total"] == 1


async def test_incomplete_turn_does_not_break_next_turn_persistence():
    """崩溃遗留未完成 Turn：下一轮正常落库，历史原样保留，不伪造上轮回复。"""
    store = InMemoryConversationStore()
    await store.save("memory-1", [_turn_user("turn-orphan", "上一轮没答完")])
    engine, metrics = make_engine(_text_model("好的"), store=store)

    await collect(engine, "查询号源")

    messages, revision = await store.load_with_revision("memory-1", limit=100)
    assert [m.content for m in messages] == ["上一轮没答完", "查询号源", "好的"]
    assert messages[0].turn_id == "turn-orphan"
    assert messages[1].turn_id == messages[2].turn_id != "turn-orphan"
    assert [m.sequence for m in messages] == [1, 2, 3]
    assert revision == 2
    assert metrics.snapshot()["counters"]["memory_incomplete_turn_total"] == 1


async def test_memory_not_persisted_is_degraded_not_task_unknown():
    """记忆未保存 → memory 降级事件 + 指标；不是业务写未知（任务仍 SUCCEEDED）。"""
    repo = InMemoryTaskRepository()
    tracker = TaskTracker(repo)
    engine, metrics = make_engine(_text_model("好的"), store=_NotPersistedStore())
    engine.task_tracker = tracker
    profile = _RecordingProfileService()
    engine.profile_service = profile

    text, events = await collect(engine, "查询号源")
    for _ in range(5):
        await asyncio.sleep(0)

    assert text == "好的"
    degraded = [e for e in events if e.event_type.value == "degraded"]
    assert any(
        e.metadata.get("component") == "memory"
        and e.metadata.get("reason") == "concurrent_write_conflict"
        for e in degraded
    ), f"应产生 memory 降级事件：{[e.metadata for e in degraded]}"
    end = events[-1]
    assert end.event_type.value == "agent_end"
    assert end.metadata["degraded"] is True
    assert metrics.snapshot()["counters"]["memory_save_not_persisted_total"] == 1
    assert profile.calls == [], "落库未成功时不得触发画像抽取"

    task = repo.get_task(engine.task_tracker.task_id)
    assert task.status == "SUCCEEDED", "记忆未保存不得折算成任务 UNKNOWN"
    assert metrics.snapshot()["counters"]["task_unknown_total"] == 0
