from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from benchmarks.runner import BenchmarkRunner
from benchmarks.scenarios import fairness, latency, memory, multi_instance, redis_latency

TIMEOUT = 1.0


async def _bounded(coro):
    return await asyncio.wait_for(coro, timeout=TIMEOUT)


async def _fails(coro, message):
    with pytest.raises(RuntimeError, match=message):
        await _bounded(coro)


def _runner():
    return BenchmarkRunner(warmup_iterations=0)


def _latency(call, iterations=6, concurrency=2, warmup=0):
    return BenchmarkRunner(warmup_iterations=warmup).run_latency_benchmark(
        call, iterations=iterations, concurrency=concurrency, algorithm="token_bucket"
    )


def _redis_run():
    return redis_latency._benchmark_algorithm("token_bucket", _runner(), "redis://test")


def _multi_run():
    return multi_instance._benchmark_algorithm("token_bucket", "redis://test")


def _backend(**attrs):
    backend = MagicMock()
    backend.initialize = AsyncMock()
    backend.check_and_increment = AsyncMock(return_value=SimpleNamespace(allowed=True))
    backend.reset = AsyncMock()
    backend.close = AsyncMock()
    for name, value in attrs.items():
        setattr(backend, name, value)
    return backend


async def test_latency_counts_warmup_and_iterations():
    func = AsyncMock(return_value=None)
    result = await _bounded(_latency(func, iterations=20, concurrency=4, warmup=3))
    assert (func.await_count, result.iterations, result.concurrency) == (23, 20, 4)
    assert result.algorithm == "token_bucket"


async def test_latency_all_workers_fail():
    with pytest.raises(RuntimeError, match="boom"):
        await _bounded(
            _latency(AsyncMock(side_effect=RuntimeError("boom")), iterations=6, concurrency=3)
        )


async def test_partial_failure_cancels_and_drains_siblings():
    started = cancelled = 0
    siblings_started = asyncio.Event()

    async def call():
        nonlocal started, cancelled
        started += 1
        if started == 1:
            await siblings_started.wait()
            raise RuntimeError("boom")
        if started == 2:
            siblings_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise

    await _fails(_latency(call, 10), "boom")
    assert (started, cancelled) == (2, 1)


async def test_self_cancelled_worker_fails():
    calls = 0

    async def call():
        nonlocal calls
        calls += 1
        if calls == 1:
            assert (task := asyncio.current_task()) is not None
            task.cancel()
            await asyncio.sleep(0)
        await asyncio.sleep(0)

    with pytest.raises(asyncio.CancelledError):
        await _bounded(_latency(call, 4))


async def test_caller_cancellation_drains_workers():
    started = cancelled = 0
    all_started = asyncio.Event()

    async def call():
        nonlocal started, cancelled
        started += 1
        if started == 2:
            all_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise

    task = asyncio.create_task(_latency(call))
    await _bounded(all_started.wait())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await _bounded(task)
    assert (started, cancelled) == (2, 2)


async def test_latency_scenario_closes_backend_on_failure(monkeypatch):
    backend = _backend(check_and_increment=AsyncMock(side_effect=RuntimeError("local failure")))
    monkeypatch.setattr(latency, "CONCURRENCY_LEVELS", (2,))
    monkeypatch.setattr(latency, "WARMUP_CALLS", 0)
    with patch.object(latency, "LocalBackend", return_value=backend):
        await _fails(latency._benchmark_algorithm("token_bucket", _runner()), "local failure")
    backend.close.assert_awaited_once()


@pytest.mark.parametrize("fail_on", [None, 4])
async def test_memory_scenario_counts_and_closes_backends(monkeypatch, fail_on):
    total = 0

    async def check(*args):
        nonlocal total
        total += 1
        if total == fail_on:
            raise RuntimeError("memory failure")

    backends = [_backend(check_and_increment=AsyncMock(side_effect=check)) for _ in range(2)]
    monkeypatch.setattr(memory, "KEY_COUNTS", (2, 3))
    with patch.object(memory, "LocalBackend", side_effect=backends):
        if fail_on is None:
            results = await _bounded(memory._benchmark_algorithm("token_bucket", _runner()))
            assert [result.key_count for result in results] == [2, 3]
        else:
            await _fails(memory._benchmark_algorithm("token_bucket", _runner()), "memory failure")
    assert all(backend.close.await_count == 1 for backend in backends)
    expected = [2, 3] if fail_on is None else [2, 2]
    assert [b.check_and_increment.await_count for b in backends] == expected


async def test_fairness_order_and_close(monkeypatch):
    outcomes = [SimpleNamespace(allowed=i < 2) for i in range(6)]
    backend = _backend(check_and_increment=AsyncMock(side_effect=outcomes))
    monkeypatch.setattr(fairness, "USER_COUNT", 3)
    monkeypatch.setattr(fairness, "REQUESTS_PER_USER", 2)
    monkeypatch.setattr(fairness, "CONCURRENCY", 1)
    with patch.object(fairness, "LocalBackend", return_value=backend):
        result = await _bounded(fairness._benchmark_algorithm("token_bucket"))
    assert (result.per_user_accepted, result.total_accepted) == ([2, 0, 0], 2)
    backend.close.assert_awaited_once()


@pytest.mark.parametrize(
    ("failure", "message", "resets"),
    [(None, None, 1), ("init", "redis init failed", 0), ("call", "redis call failed", 1)],
)
async def test_redis_latency_counts_and_cleanup(monkeypatch, failure, message, resets):
    backend = _backend()
    if failure == "init":
        backend.initialize = AsyncMock(side_effect=RuntimeError(message))
    elif failure == "call":
        backend.check_and_increment = AsyncMock(side_effect=RuntimeError(message))
    monkeypatch.setattr(redis_latency, "CONCURRENCY_LEVELS", (2, 3) if failure is None else (2,))
    monkeypatch.setattr(redis_latency, "WARMUP_CALLS", 1 if failure is None else 0)
    with patch.object(redis_latency, "RedisBackend", return_value=backend):
        if failure is None:
            results = await _bounded(_redis_run())
            assert [result.iterations for result in results] == [2, 3]
            assert backend.check_and_increment.await_count == 7
            backend.reset.assert_awaited_once_with("redis-latency:token_bucket")
        else:
            await _fails(_redis_run(), message)
    assert backend.reset.await_count == resets
    backend.close.assert_awaited_once()


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (None, None),
        ("init", "init failed"),
        ("measure", "measure failed"),
        ("close", "close failed"),
    ],
)
async def test_multi_instance_counts_and_cleanup(monkeypatch, failure, message):
    backend1, backend2 = _backend(), _backend()
    if failure == "init":
        backend2.initialize = AsyncMock(side_effect=RuntimeError(message))
    elif failure == "measure":
        backend1.check_and_increment = AsyncMock(side_effect=RuntimeError(message))
    elif failure == "close":
        backend1.close = AsyncMock(side_effect=RuntimeError(message))
    monkeypatch.setattr(multi_instance, "REQUESTS_PER_INSTANCE", 2)
    with patch.object(multi_instance, "RedisBackend", side_effect=[backend1, backend2]):
        if failure is None:
            result = await _bounded(_multi_run())
            assert result.total_accepted == 4
            assert all(b.check_and_increment.await_count == 2 for b in (backend1, backend2))
        else:
            await _fails(_multi_run(), message)
    backend1.close.assert_awaited_once()
    backend2.close.assert_awaited_once()
    if failure == "init":
        backend1.reset.assert_not_awaited()
    else:
        backend1.reset.assert_awaited_once_with("multi:token_bucket")
