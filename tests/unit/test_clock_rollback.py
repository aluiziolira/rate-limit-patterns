"""Clock-rollback invariants for local backends and bucket algorithms."""

from __future__ import annotations

import pytest

from rate_limit_patterns.algorithms.leaky_bucket import LeakyBucketAlgorithm
from rate_limit_patterns.algorithms.token_bucket import TokenBucketAlgorithm
from rate_limit_patterns.backend.local import LocalBackend
from rate_limit_patterns.backend.sync import SyncLocalBackend
from rate_limit_patterns.models import RateLimitConfig


def _config(
    algorithm: str,
    *,
    limit: int,
    period: int,
    burst_size: int | None = None,
) -> RateLimitConfig:
    return RateLimitConfig(
        algorithm=algorithm,  # type: ignore[arg-type]
        limit=limit,
        period=period,
        burst_size=burst_size,
        cleanup_interval=0,
        suppress_warnings=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["token_bucket", "leaky_bucket"])
async def test_async_local_rollback_does_not_double_credit(algorithm: str) -> None:
    backend = LocalBackend()
    config = _config(algorithm, limit=2, period=10, burst_size=2)

    results = [
        await backend.check_and_increment("key", config, now=now)
        for now in (1000.0, 900.0, 1000.0, 1005.0)
    ]

    assert [result.allowed for result in results] == [True, True, False, True]
    assert results[1].reset_at == pytest.approx(1010.0)
    assert results[2].reset_at == pytest.approx(1010.0)
    assert results[2].retry_after == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["token_bucket", "leaky_bucket"])
async def test_rollback_denial_metadata_anchors_reset_and_retry_gap(
    algorithm: str,
) -> None:
    backend = LocalBackend()
    config = _config(algorithm, limit=1, period=10, burst_size=1)

    first = await backend.check_and_increment("key", config, now=1000.0)
    denied = await backend.check_and_increment("key", config, now=900.0)

    assert first.allowed is True
    assert denied.allowed is False
    assert denied.remaining == 0
    assert denied.reset_at == pytest.approx(1010.0)
    assert denied.retry_after == 110


@pytest.mark.asyncio
async def test_sliding_window_rollback_preserves_future_entry_expiry() -> None:
    backend = LocalBackend()
    config = _config("sliding_window", limit=1, period=10)

    results = [
        await backend.check_and_increment("key", config, now=now)
        for now in (1000.0, 900.0, 911.0, 1010.0)
    ]

    assert [result.allowed for result in results] == [True, False, False, True]
    assert results[2].reset_at == pytest.approx(1010.0)
    assert results[2].retry_after == 99


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["token_bucket", "leaky_bucket"])
@pytest.mark.parametrize("epoch", [0.0, -100.0])
async def test_initial_zero_anchor_does_not_become_future_deadline(
    algorithm: str, epoch: float
) -> None:
    backend = LocalBackend()
    config = _config(algorithm, limit=1, period=10, burst_size=1)

    first = await backend.check_and_increment("key", config, now=epoch)
    denied = await backend.check_and_increment("key", config, now=epoch)

    assert first.allowed is True
    assert first.reset_at == pytest.approx(epoch + 10.0)
    assert denied.allowed is False
    assert denied.reset_at == pytest.approx(epoch + 10.0)
    assert denied.retry_after == 10


@pytest.mark.parametrize(
    ("algorithm", "instance"),
    [
        ("token_bucket", TokenBucketAlgorithm()),
        ("leaky_bucket", LeakyBucketAlgorithm()),
    ],
)
def test_direct_compute_distinguishes_spent_zero_anchor_from_initial(
    algorithm: str, instance: TokenBucketAlgorithm | LeakyBucketAlgorithm
) -> None:
    config = _config(algorithm, limit=2, period=10, burst_size=2)
    state = instance.initial_state(config)
    allowed: list[bool] = []
    metadata: dict[str, object] = {}
    for now in (0.0, -100.0, 0.0):
        is_allowed, state, metadata = instance.compute(state, config, now)
        allowed.append(is_allowed)

    assert allowed == [True, True, False]
    assert metadata["retry_after"] == 5
    assert metadata["reset_at"] == pytest.approx(10.0)
    expected_keys = (
        {"tokens", "last_refill"} if algorithm == "token_bucket" else {"queue_size", "last_leak"}
    )
    assert set(state) == expected_keys


def test_token_bucket_initial_detection_independent_of_capacity() -> None:
    algorithm = TokenBucketAlgorithm()
    burst_two = _config("token_bucket", limit=2, period=10, burst_size=2)
    burst_one = _config("token_bucket", limit=1, period=10, burst_size=1)
    state = algorithm.initial_state(burst_two)
    allowed: list[bool] = []
    metadata: dict[str, object] = {}
    for config, now in (
        (burst_two, 0.0),
        (burst_one, -100.0),
        (burst_one, 0.0),
    ):
        is_allowed, state, metadata = algorithm.compute(state, config, now)
        allowed.append(is_allowed)

    assert allowed == [True, True, False]
    assert metadata["retry_after"] == 10
    assert metadata["reset_at"] == pytest.approx(10.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["token_bucket", "leaky_bucket", "sliding_window"])
async def test_policy_extension_preserves_entry_after_rollback(algorithm: str) -> None:
    backend = LocalBackend()
    burst = None if algorithm == "sliding_window" else 1
    short_config = _config(algorithm, limit=1, period=10, burst_size=burst)
    long_config = _config(algorithm, limit=1, period=100, burst_size=burst)

    allowed = await backend.check_and_increment("key", short_config, now=1000.0)
    denied = await backend.check_and_increment("key", long_config, now=900.0)
    still_denied = await backend.check_and_increment("key", long_config, now=1010.0)

    assert allowed.allowed is True
    assert denied.allowed is False
    assert denied.reset_at == pytest.approx(1100.0)
    assert still_denied.allowed is False
    assert still_denied.reset_at == pytest.approx(1100.0)


@pytest.mark.asyncio
async def test_async_local_reads_clock_inside_key_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = LocalBackend()
    config = _config("token_bucket", limit=1, period=1, burst_size=1)
    lock = backend._lock_for_key("key")
    observed: list[bool] = []
    original_now = backend._core.now

    def spy(now: float | None) -> tuple[float, float]:
        observed.append(lock.locked())
        return original_now(now)

    monkeypatch.setattr(backend._core, "now", spy)

    await backend.check_and_increment("key", config)
    await backend.get_metrics("key")

    assert observed == [True, True]


def test_sync_local_reads_clock_inside_key_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = SyncLocalBackend()
    config = _config("token_bucket", limit=1, period=1, burst_size=1)
    lock = backend._lock_for_key("key")
    observed: list[bool] = []
    original_now = backend._core.now

    def spy(now: float | None) -> tuple[float, float]:
        observed.append(lock.locked())
        return original_now(now)

    monkeypatch.setattr(backend._core, "now", spy)

    backend.check_and_increment("key", config)
    backend.get_metrics("key")

    assert observed == [True, True]


@pytest.mark.parametrize("algorithm", ["token_bucket", "leaky_bucket"])
def test_sync_local_rollback_does_not_double_credit(algorithm: str) -> None:
    backend = SyncLocalBackend()
    config = _config(algorithm, limit=2, period=10, burst_size=2)

    results = [
        backend.check_and_increment("key", config, now=now)
        for now in (1000.0, 900.0, 1000.0, 1010.0)
    ]

    assert [result.allowed for result in results] == [True, True, False, True]


@pytest.mark.asyncio
async def test_async_local_leaky_bucket_retains_queue_drain_time_after_capacity_reduction() -> None:
    backend = LocalBackend()
    wide_config = _config("leaky_bucket", limit=10, period=10, burst_size=10)
    narrow_config = _config("leaky_bucket", limit=1, period=10, burst_size=1)

    for _ in range(10):
        result = await backend.check_and_increment("key", wide_config, now=1000.0)
        assert result.allowed is True

    rollback_denied = await backend.check_and_increment("key", narrow_config, now=900.0)
    still_denied = await backend.check_and_increment("key", narrow_config, now=1010.0)
    drained = await backend.check_and_increment("key", narrow_config, now=1100.0)

    assert rollback_denied.allowed is False
    assert rollback_denied.reset_at == pytest.approx(1100.0)
    assert rollback_denied.retry_after == 200
    assert still_denied.allowed is False
    assert still_denied.reset_at == pytest.approx(1100.0)
    assert still_denied.retry_after == 90
    assert drained.allowed is True


def test_sync_local_leaky_bucket_retains_queue_drain_time_after_capacity_reduction() -> None:
    backend = SyncLocalBackend()
    wide_config = _config("leaky_bucket", limit=10, period=10, burst_size=10)
    narrow_config = _config("leaky_bucket", limit=1, period=10, burst_size=1)

    for _ in range(10):
        result = backend.check_and_increment("key", wide_config, now=1000.0)
        assert result.allowed is True

    rollback_denied = backend.check_and_increment("key", narrow_config, now=900.0)
    still_denied = backend.check_and_increment("key", narrow_config, now=1010.0)
    drained = backend.check_and_increment("key", narrow_config, now=1100.0)

    assert rollback_denied.allowed is False
    assert rollback_denied.reset_at == pytest.approx(1100.0)
    assert rollback_denied.retry_after == 200
    assert still_denied.allowed is False
    assert still_denied.reset_at == pytest.approx(1100.0)
    assert still_denied.retry_after == 90
    assert drained.allowed is True
