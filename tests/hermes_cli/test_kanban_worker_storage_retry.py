"""A Kanban owner's transient storage verdict is retried before the worker is failed.

``kanban.run`` is idempotent per attempt, so the owner answering ``storage_unavailable`` (its
state.db writer mutex stayed busy past the write patience) is local contention, not a lost claim.
Failing the worker there books a crash against the card and throws the run's work away, so the
client retries a few short jittered waits first. A full disk and every refusal stay fatal at once.
"""

import asyncio
from contextlib import asynccontextmanager

import pytest

from hermes_cli import gateway_client, kanban_worker_client


def _owner(rpc):
    @asynccontextmanager
    async def connect():
        class _Client:
            events = asyncio.Queue()

            async def rpc(self, method, **params):
                return rpc(method, **params)

        yield _Client()

    return connect


def _storage_busy(cause=None):
    data = {"reason": "storage_unavailable"}
    if cause:
        data["cause"] = cause
    return gateway_client.GatewayRPCError("storage_unavailable", 5001, data)


_TERMINAL = {"session_id": "s1", "receipt": {"status": "terminal", "admission_id": "a1"}}


@pytest.fixture
def harness(monkeypatch, tmp_path):
    from gateway import session_kanban

    delays = []

    def backoff(attempt, *, base_delay=5.0, max_delay=120.0, jitter_ratio=0.5):
        delays.append(base_delay)
        return base_delay

    monkeypatch.setattr("agent.retry_utils.jittered_backoff", backoff)
    monkeypatch.setattr(kanban_worker_client.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(session_kanban, "worker_result", lambda *_: {"exit_code": 0, "last_output": "card closed"})
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    return delays, str(tmp_path / "kanban.db")


@pytest.mark.asyncio
async def test_storage_busy_is_retried_then_the_submission_succeeds(harness, monkeypatch):
    delays, board_db = harness
    calls = []

    def rpc(method, **params):
        calls.append(method)
        if len(calls) <= 2:
            raise _storage_busy()
        return _TERMINAL

    monkeypatch.setattr(gateway_client, "connect_gateway", _owner(rpc))

    assert await kanban_worker_client.run({"task_id": "t1"}, board_db) == 0
    assert calls == ["kanban.run"] * 3
    assert delays == [1.0, 2.0]


@pytest.mark.asyncio
async def test_storage_retries_are_bounded(harness, monkeypatch):
    delays, board_db = harness
    calls = []

    def rpc(method, **params):
        calls.append(method)
        raise _storage_busy()

    monkeypatch.setattr(gateway_client, "connect_gateway", _owner(rpc))

    with pytest.raises(gateway_client.GatewayRPCError):
        await kanban_worker_client.run({"task_id": "t1"}, board_db)
    assert len(calls) == 1 + len(kanban_worker_client.STORAGE_RETRY_DELAYS_S)
    assert delays == list(kanban_worker_client.STORAGE_RETRY_DELAYS_S)


@pytest.mark.asyncio
async def test_a_full_disk_is_not_retried(harness, monkeypatch):
    delays, board_db = harness
    calls = []

    def rpc(method, **params):
        calls.append(method)
        raise _storage_busy(cause="disk_full")

    monkeypatch.setattr(gateway_client, "connect_gateway", _owner(rpc))

    with pytest.raises(gateway_client.GatewayRPCError):
        await kanban_worker_client.run({"task_id": "t1"}, board_db)
    assert calls == ["kanban.run"]
    assert delays == []


@pytest.mark.asyncio
async def test_a_refusal_is_not_retried(harness, monkeypatch):
    delays, board_db = harness
    calls = []

    def rpc(method, **params):
        calls.append(method)
        raise gateway_client.GatewayRPCError("stale_kanban_claim", 4001, {"reason": "stale_kanban_claim"})

    monkeypatch.setattr(gateway_client, "connect_gateway", _owner(rpc))

    with pytest.raises(gateway_client.GatewayRPCError):
        await kanban_worker_client.run({"task_id": "t1"}, board_db)
    assert calls == ["kanban.run"]
    assert delays == []


async def _no_sleep(_seconds):
    return None
