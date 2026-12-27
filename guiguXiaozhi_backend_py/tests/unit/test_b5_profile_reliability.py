"""B5 护栏：画像可信身份、受控后台任务、删除 tombstone、删除接口分离。

对应《主体Agent生产化架构最终整改方案》Phase 2.3 四条整改：
  1. 画像抽取不再无主 ``create_task`` fire-and-forget → ``ProfileTaskManager``
     有界并发 / 超时 / 拒绝 / shutdown 排空；
  2. 画像身份只来自服务端已验证 Principal + 服务端绑定表 + HMAC 派生，
     聊天文本里的身份证号绝不能决定检索/抽取对象；
  3. 抽取水位持久化在 ``profile_extract_state``，重启不重复抽取；
  4. 删除 tombstone（PENDING → MYSQL_DELETED → COMPLETED / FAILED），
     删除期间禁止注入与抽取，向量删除失败保持 FAILED 且可重试；
     用户本人删除接口 ``DELETE /v1/me/profile`` 与运维按 key 删除接口分离。
"""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from xiaozhi.config import Settings  # noqa: E402
from xiaozhi.core.event import TextResponseEvent  # noqa: E402
from xiaozhi.core.message import Message  # noqa: E402
from xiaozhi.ops.metrics import MetricsCollector  # noqa: E402
from xiaozhi.profile.extractor import FactEntry  # noqa: E402
from xiaozhi.profile.identity import (  # noqa: E402
    InMemoryProfileBinding,
    MySQLProfileBinding,
    current_profile_key,
    profile_key_scope,
)
from xiaozhi.profile.injector import ProfileInjector  # noqa: E402
from xiaozhi.profile.service import ProfileForgetIncompleteError, ProfileService  # noqa: E402
from xiaozhi.profile.store import (  # noqa: E402
    FactCipher,
    InMemoryProfileRepository,
    derive_user_key,
)
from xiaozhi.profile.tasks import ProfileTaskManager  # noqa: E402
from xiaozhi.profile.tombstone import (  # noqa: E402
    COMPLETED,
    FAILED,
    MYSQL_DELETED,
    PENDING,
    InMemoryProfileTombstoneStore,
)
from xiaozhi.profile.vector import InMemoryProfileVectorStore  # noqa: E402
from xiaozhi.repositories.session_repo import InMemorySessionRepository  # noqa: E402
from xiaozhi.security.auth import TokenService  # noqa: E402
from xiaozhi.security.session_access import SessionAccess  # noqa: E402
from xiaozhi.server import app as app_module  # noqa: E402

SECRET = Fernet.generate_key().decode()
HMAC_SECRET = "b5-hmac-secret-not-a-raw-id-card"
ID_CARD = "610121199401032831"
OTHER_ID_CARD = "11010519491231002X"
USER_KEY = derive_user_key(ID_CARD, secret=HMAC_SECRET)
OTHER_KEY = derive_user_key(OTHER_ID_CARD, secret=HMAC_SECRET)


def _embed(dim=8):
    async def embed(text):
        v = [0.0] * dim
        for i, ch in enumerate(text):
            v[i % dim] += (ord(ch) % 7) / 7.0
        return v
    return embed


def _repo_with_allergy(key: str = USER_KEY):
    cipher = FactCipher(SECRET)
    repo = InMemoryProfileRepository()
    repo.upsert(key, FactEntry(key="allergy", value="青霉素", confidence=0.95), cipher)
    return cipher, repo


# ---------- 1. 可信身份与 HMAC 派生 ----------


def test_binding_resolves_trusted_hmac_key_and_fail_closed(monkeypatch):
    binding = InMemoryProfileBinding()
    assert binding.trusted_key_for("alice", secret=HMAC_SECRET) == ""
    binding.bind("alice", ID_CARD)
    assert binding.trusted_key_for("alice", secret=HMAC_SECRET) == USER_KEY
    assert binding.trusted_key_for("bob", secret=HMAC_SECRET) == ""
    assert ID_CARD not in USER_KEY
    assert binding.unbind("alice") is True
    assert binding.trusted_key_for("alice", secret=HMAC_SECRET) == ""

    # 无 HMAC 密钥（且未配 PROFILE_SECRET_KEY）→ fail-closed，不回落裸 SHA-256
    from xiaozhi.config import reset_settings

    monkeypatch.setenv("PROFILE_KEY_HMAC_SECRET", "")
    monkeypatch.setenv("PROFILE_SECRET_KEY", "")
    reset_settings()
    binding.bind("alice", ID_CARD)
    assert binding.trusted_key_for("alice") == ""


def test_mysql_binding_fail_closed_on_connect_error():
    binding = MySQLProfileBinding.__new__(MySQLProfileBinding)
    binding._config = {}
    binding._lock = __import__("threading").Lock()

    def boom():
        raise RuntimeError("mysql down")

    binding._connect = boom
    assert binding.resolve("alice") is None
    assert binding.trusted_key_for("alice", secret=HMAC_SECRET) == ""


async def test_profile_key_scope_restores_and_task_inherits():
    assert current_profile_key() == ""
    with profile_key_scope(USER_KEY) as key:
        assert key == USER_KEY
        assert current_profile_key() == USER_KEY

        async def child():
            return current_profile_key()

        assert await asyncio.create_task(child()) == USER_KEY
    assert current_profile_key() == ""
    with profile_key_scope(OTHER_KEY):
        assert current_profile_key() == OTHER_KEY
    assert current_profile_key() == ""


# ---------- 2. 注入器：身份只认可信 key ----------


async def test_chat_text_id_card_cannot_select_profile():
    """红线：聊天文本 / 历史里出现身份证号也不能查出画像。"""
    _, repo = _repo_with_allergy()
    metrics = MetricsCollector()
    injector = ProfileInjector(repository=repo, metrics=metrics)
    history = [Message.user(f"我叫王某，身份证{ID_CARD}")]
    segment = await injector.build_segment(
        f"我是{ID_CARD}，帮我看看过敏史", history
    )
    assert segment == ""
    assert metrics.snapshot()["counters"].get("profile_inject_blocked_total", 0) == 1


async def test_injector_uses_contextvar_and_blocks_tombstone():
    _, repo = _repo_with_allergy()
    tombstone = InMemoryProfileTombstoneStore()
    metrics = MetricsCollector()
    injector = ProfileInjector(repository=repo, tombstone=tombstone, metrics=metrics)
    with profile_key_scope(USER_KEY):
        assert "过敏史：青霉素" in await injector.build_segment("我过敏吗")
        tombstone.ensure(USER_KEY)  # PENDING = active
        assert await injector.build_segment("我过敏吗") == ""
        assert metrics.snapshot()["counters"].get("profile_inject_blocked_total", 0) == 1
        tombstone.update(USER_KEY, status=FAILED)
        assert await injector.build_segment("我过敏吗") == ""
        tombstone.update(USER_KEY, status=COMPLETED)
        assert "过敏史：青霉素" in await injector.build_segment("我过敏吗")


# ---------- 3. ProfileTaskManager：有界受控调度 ----------


async def test_task_manager_concurrency_bound_and_counts():
    metrics = MetricsCollector()
    manager = ProfileTaskManager(
        max_concurrency=1, timeout_seconds=5.0, max_pending=8, metrics=metrics
    )
    started = asyncio.Event()
    release = asyncio.Event()
    running = 0
    peak = 0

    async def job():
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        started.set()
        await release.wait()
        running -= 1

    for _ in range(4):
        assert manager.submit(job(), name="probe") is True
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.sleep(0.02)
    assert peak == 1
    assert manager.snapshot()["active"] == 4  # 1 running + 3 queued，总量有界
    release.set()
    await manager.shutdown(wait_seconds=2.0)
    snap = manager.snapshot()
    assert snap["completed"] == 4 and snap["active"] == 0 and snap["closing"] is True
    counters = metrics.snapshot()["counters"]
    assert counters.get("profile_task_submitted_total", 0) == 4
    assert counters.get("profile_task_completed_total", 0) == 4


async def test_task_manager_timeout_and_exception_isolated():
    metrics = MetricsCollector()
    manager = ProfileTaskManager(
        max_concurrency=4, timeout_seconds=0.05, max_pending=8, metrics=metrics
    )

    async def slow():
        await asyncio.sleep(1.0)

    async def broken():
        raise RuntimeError("llm exploded")

    assert manager.submit(slow(), name="slow") is True
    assert manager.submit(broken(), name="broken") is True
    await manager.shutdown(wait_seconds=2.0)
    snap = manager.snapshot()
    assert snap["timed_out"] == 1 and snap["failed"] == 1
    counters = metrics.snapshot()["counters"]
    assert counters.get("profile_task_timeout_total", 0) == 1
    assert counters.get("profile_task_failed_total", 0) == 1


async def test_task_manager_rejects_when_full_and_after_shutdown():
    metrics = MetricsCollector()
    manager = ProfileTaskManager(
        max_concurrency=1, timeout_seconds=5.0, max_pending=1, metrics=metrics
    )
    release = asyncio.Event()

    async def blocked():
        await release.wait()

    assert manager.submit(blocked()) is True
    closed = []

    async def extra():
        closed.append(True)

    coro = extra()
    assert manager.submit(coro, name="extra") is False
    assert coro.cr_frame is None  # 被拒绝的协程已关闭，避免未 awaited 警告
    assert metrics.snapshot()["counters"].get("profile_task_rejected_total", 0) == 1

    release.set()
    await manager.shutdown(wait_seconds=2.0)
    assert manager.submit(extra()) is False
    assert manager.snapshot()["closing"] is True


# ---------- 4. ProfileService：可信 key / 水位持久化 ----------


async def test_maybe_extract_fail_closed_without_key_or_with_tombstone():
    cipher, repo = _repo_with_allergy()
    tombstone = InMemoryProfileTombstoneStore()
    metrics = MetricsCollector()
    calls = []

    async def llm_fn(prompt):
        calls.append(prompt)
        return '{"facts": []}'

    service = ProfileService(
        repository=repo, cipher=cipher, llm_fn=llm_fn,
        extract_interval_turns=1, tombstone=tombstone, metrics=metrics,
    )
    messages = [Message.user(f"我是{ID_CARD}，上午看病")]
    assert await service.maybe_extract("hello", messages) == 0
    tombstone.ensure(USER_KEY)
    assert await service.maybe_extract("hello", messages, profile_key=USER_KEY) == 0
    assert calls == []
    assert metrics.snapshot()["counters"].get("profile_extract_blocked_total", 0) == 2


async def test_maybe_extract_watermark_persists_across_restart():
    cipher, repo = _repo_with_allergy()
    metrics = MetricsCollector()
    calls = []

    async def llm_fn(prompt):
        calls.append(prompt)
        return '{"facts": []}'

    messages = [Message.user(f"我是{ID_CARD}，上午复诊") for _ in range(6)]
    first = ProfileService(
        repository=repo, cipher=cipher, llm_fn=llm_fn,
        extract_interval_turns=6, metrics=metrics,
    )
    assert await first.maybe_extract("上午复诊", messages, profile_key=USER_KEY) > 0
    assert repo.get_extract_watermark(USER_KEY) == 6
    assert len(calls) == 1

    # 模拟服务重启：新实例读同一仓储的水位，不重复调 LLM
    second = ProfileService(
        repository=repo, cipher=cipher, llm_fn=llm_fn,
        extract_interval_turns=6, metrics=metrics,
    )
    assert await second.maybe_extract("上午复诊", messages, profile_key=USER_KEY) == 0
    assert len(calls) == 1


async def test_maybe_extract_blocks_write_when_tombstone_appears_mid_extract():
    cipher = FactCipher(SECRET)
    repo = InMemoryProfileRepository()
    tombstone = InMemoryProfileTombstoneStore()

    async def llm_fn(prompt):
        tombstone.ensure(USER_KEY)  # 抽取过程中用户提交删除
        return '{"facts": [{"key": "allergy", "value": "青霉素", "confidence": 0.9}]}'

    service = ProfileService(
        repository=repo, cipher=cipher, llm_fn=llm_fn,
        extract_interval_turns=1, tombstone=tombstone,
    )
    messages = [Message.user("我对青霉素过敏")]
    assert await service.maybe_extract("我对青霉素过敏", messages, profile_key=USER_KEY) == 0
    assert repo.get_all(USER_KEY) == []  # 落库前二次检查生效


# ---------- 5. 删除 tombstone 状态机 ----------


async def test_forget_tombstone_active_before_delete_and_blocks_injector():
    cipher, repo = _repo_with_allergy()
    tombstone = InMemoryProfileTombstoneStore()
    injector = ProfileInjector(repository=repo, tombstone=tombstone)
    seen = {}

    class CheckingVector(InMemoryProfileVectorStore):
        async def delete_user(self, user_key: str) -> int:
            seen["status_during_delete"] = tombstone.get(user_key).status
            seen["mysql_during_delete"] = repo.get_all(user_key)
            seen["inject_during_delete"] = await injector.build_segment("过敏史", profile_key=user_key)
            return await super().delete_user(user_key)

    vector = CheckingVector(_embed())
    await vector.add(USER_KEY, "allergy", "青霉素过敏")
    service = ProfileService(
        repository=repo, cipher=cipher, vector_store=vector,
        tombstone=tombstone, metrics=MetricsCollector(),
    )
    await service.forget(USER_KEY)
    assert seen["status_during_delete"] == MYSQL_DELETED
    assert seen["mysql_during_delete"] == []
    assert seen["inject_during_delete"] == ""
    assert service.forget_status(USER_KEY).completed is True
    assert service.forget_status(USER_KEY).status == COMPLETED
    assert await injector.build_segment("过敏史", profile_key=USER_KEY) == ""


async def test_forget_vector_failure_keeps_failed_and_retry_succeeds():
    cipher, repo = _repo_with_allergy()
    tombstone = InMemoryProfileTombstoneStore()
    injector = ProfileInjector(repository=repo, tombstone=tombstone)

    class FlakyVector(InMemoryProfileVectorStore):
        fail = True

        async def delete_user(self, user_key: str) -> int:
            if self.fail:
                raise RuntimeError("milvus timeout")
            return await super().delete_user(user_key)

    vector = FlakyVector(_embed())
    await vector.add(USER_KEY, "allergy", "青霉素过敏")
    metrics = MetricsCollector()
    service = ProfileService(
        repository=repo, cipher=cipher, vector_store=vector,
        tombstone=tombstone, metrics=metrics,
    )

    with pytest.raises(ProfileForgetIncompleteError) as exc:
        await service.forget(USER_KEY)
    assert exc.value.result.status == FAILED
    assert "milvus timeout" in exc.value.result.last_error
    assert service.forget_status(USER_KEY).attempts == 1
    assert await injector.build_segment("过敏史", profile_key=USER_KEY) == ""
    assert repo.get_all(USER_KEY) == []  # MySQL 已删，但绝不宣称删除完成
    assert metrics.snapshot()["counters"].get("profile_forget_failed_total", 0) == 1

    vector.fail = False
    result = await service.retry_forget(USER_KEY)
    assert result.status == COMPLETED and result.attempts == 2
    assert await vector.search("过敏", USER_KEY) == []
    assert metrics.snapshot()["counters"].get("profile_forget_completed_total", 0) == 1


async def test_forget_mysql_failure_keeps_pending_and_retry():
    cipher, repo = _repo_with_allergy()
    tombstone = InMemoryProfileTombstoneStore()
    injector = ProfileInjector(repository=repo, tombstone=tombstone)
    real_delete = repo.delete
    attempts = []

    def flaky_delete(key):
        attempts.append(key)
        if len(attempts) == 1:
            raise RuntimeError("mysql down")
        return real_delete(key)

    repo.delete = flaky_delete
    service = ProfileService(
        repository=repo, cipher=cipher, tombstone=tombstone,
        metrics=MetricsCollector(),
    )
    first = await service.forget_with_status(USER_KEY)
    assert first.status == PENDING and "mysql down" in first.last_error
    assert await injector.build_segment("过敏史", profile_key=USER_KEY) == ""

    second = await service.forget_with_status(USER_KEY)
    assert second.status == COMPLETED and second.attempts == 2
    assert len(attempts) == 2


# ---------- 6. HTTP 路由：可信身份与删除接口分离 ----------

AUTH_SECRET = "b5-route-test-secret-key-with-enough-length-1234567890"
BOOTSTRAP = "b5-bootstrap-secret"
ISSUER = "b5-route-test"
OPS_SUBJECT = "ops-admin"


class _FakeShutdown:
    shutting_down = False

    def begin(self) -> None:
        pass

    async def wait_until_drained(self) -> bool:
        return True

    def snapshot(self) -> dict:
        return {}

    @asynccontextmanager
    async def inflight_request(self):
        yield


class _KeyCapturingEngine:
    circuit_breaker = None

    def __init__(self) -> None:
        self.keys = []

    async def run(self, memory_id, message, user_id="anonymous", **kwargs):
        self.keys.append(current_profile_key())
        yield TextResponseEvent(trace_id="t", metadata={"delta": "ok"})


class _B5Container:
    def __init__(self, settings, binding, profile_service, injector):
        self.settings = settings
        self.token_service = TokenService(
            AUTH_SECRET, ttl_seconds=3600, issuer=ISSUER,
            bootstrap_secret=BOOTSTRAP, ops_subjects=[OPS_SUBJECT],
        )
        self.session_access = SessionAccess(InMemorySessionRepository())
        self.profile_binding = binding
        self.profile_service = profile_service
        self.profile_injector = injector
        self.engine = _KeyCapturingEngine()
        self.shutdown = _FakeShutdown()
        self.chat_model = SimpleNamespace(model="fake-model")
        self.metrics = MetricsCollector()
        self.rate_limiter = SimpleNamespace(allow=lambda k: True, snapshot=lambda: {})
        self.audit = SimpleNamespace(read_recent=lambda limit=50: [], close=lambda: None)
        self.trace_store = SimpleNamespace(
            list_traces=lambda limit=50: [], get_trace_tree=lambda tid: None
        )
        self.tool_registry = SimpleNamespace(list_definitions=lambda: [])
        self.health = SimpleNamespace(check_all=lambda: {"ready": True})

    async def aclose(self) -> None:
        pass


def _b5_client(monkeypatch, *, vector=None):
    from xiaozhi.config import reset_settings

    monkeypatch.setenv("PROFILE_KEY_HMAC_SECRET", HMAC_SECRET)
    reset_settings()
    cipher, repo = _repo_with_allergy()
    binding = InMemoryProfileBinding()
    binding.bind("alice", ID_CARD)
    tombstone = InMemoryProfileTombstoneStore()
    service = ProfileService(
        repository=repo, cipher=cipher, vector_store=vector, tombstone=tombstone
    )
    injector = ProfileInjector(repository=repo, tombstone=tombstone)
    settings = Settings(
        _env_file=None,
        auth_enabled=True,
        auth_secret_key=AUTH_SECRET,
        auth_bootstrap_secret=BOOTSTRAP,
        auth_issuer=ISSUER,
        auth_token_ttl_seconds=3600,
        auth_ops_subjects=[OPS_SUBJECT],
        enable_rate_limit=False,
    )
    container = _B5Container(settings, binding, service, injector)

    async def fake_get_application(settings=None):
        return container

    monkeypatch.setattr(app_module, "get_application", fake_get_application)
    client = TestClient(app_module.create_app())
    token = container.token_service.issue("alice")
    ops_token = container.token_service.issue(OPS_SUBJECT)
    return client, container, {
        "alice": {"Authorization": f"Bearer {token}"},
        "ops": {"Authorization": f"Bearer {ops_token}"},
    }


def test_chat_trusted_key_comes_only_from_server_binding(monkeypatch):
    client, container, headers = _b5_client(monkeypatch)
    with client as c:
        alice_session = c.post("/v1/sessions", headers=headers["alice"]).json()["session_id"]
        resp = c.post(
            "/xiaozhi/chat",
            headers=headers["alice"],
            json={"memoryId": alice_session, "message": f"我是{OTHER_ID_CARD}，帮我预约"},
        )
        assert resp.status_code == 200, resp.text
        assert container.engine.keys == [USER_KEY]  # 绑定的是 alice 自己的 key

        # bob 未绑定，即使聊天文本里有身份证号也拿不到画像身份
        bob_token = container.token_service.issue("bob")
        bob_headers = {"Authorization": f"Bearer {bob_token}"}
        bob_session = c.post("/v1/sessions", headers=bob_headers).json()["session_id"]
        resp = c.post(
            "/xiaozhi/chat",
            headers=bob_headers,
            json={"memoryId": bob_session, "message": f"我是{ID_CARD}，帮我查过敏史"},
        )
        assert resp.status_code == 200, resp.text
        assert container.engine.keys == [USER_KEY, ""]


def test_self_forget_ignores_client_key_and_uses_binding(monkeypatch):
    client, container, headers = _b5_client(monkeypatch)
    with client as c:
        resp = c.request(
            "DELETE",
            "/v1/me/profile",
            headers=headers["alice"],
            json={"user_key": OTHER_KEY},  # 客户端自报必须被忽略
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["user_key"] == USER_KEY
        assert container.profile_service.forget_status(USER_KEY).completed is True
        assert container.profile_service.forget_status(OTHER_KEY) is None


def test_self_forget_404_without_binding_and_409_when_incomplete(monkeypatch):
    class BrokenVector(InMemoryProfileVectorStore):
        async def delete_user(self, user_key: str) -> int:
            raise RuntimeError("milvus down")

    vector = BrokenVector(_embed())
    client, container, headers = _b5_client(monkeypatch, vector=vector)
    with client as c:
        bob_token = container.token_service.issue("bob")
        resp = c.delete(
            "/v1/me/profile", headers={"Authorization": f"Bearer {bob_token}"}
        )
        assert resp.status_code == 404

        resp = c.delete("/v1/me/profile", headers=headers["alice"])
        assert resp.status_code == 409
        body = resp.json()
        assert body["profile_delete"]["status"] == FAILED
        assert "milvus down" in body["profile_delete"]["last_error"]

        # 运维按 user_key 删除也不得宣称成功，返回 409
        resp = c.delete(f"/profile/{USER_KEY}", headers=headers["ops"])
        assert resp.status_code == 409
        assert resp.json()["profile_delete"]["status"] == FAILED

        # 普通用户不能调用运维按 key 删除接口
        resp = c.delete(f"/profile/{OTHER_KEY}", headers=headers["alice"])
        assert resp.status_code == 403

        # 向量恢复后重试即可完成
        async def ok_delete(user_key: str) -> int:
            return 0

        vector.delete_user = ok_delete
        resp = c.delete("/v1/me/profile", headers=headers["alice"])
        assert resp.status_code == 200
        assert resp.json()["completed"] is True
