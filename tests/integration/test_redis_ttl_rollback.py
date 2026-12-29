"""TTL coverage for Redis TIME rollback/future anchors (skipped unless REDIS_URL is set)."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from redis.asyncio import Redis as AsyncRedis

from rate_limit_patterns.backend.redis import RedisBackend
from rate_limit_patterns.models import RateLimitConfig

pytestmark = pytest.mark.skipif(not os.getenv("REDIS_URL"), reason="REDIS_URL not set")

PREFIX = "ttl-rollback:"
BASE_TTL_SECONDS = 4
FUTURE_GAP_SECONDS = 100


@pytest_asyncio.fixture
async def backend(redis_url: str) -> AsyncGenerator[RedisBackend, None]:
    backend = RedisBackend(url=redis_url, key_prefix=PREFIX)
    await backend.initialize()
    yield backend
    await backend.close()


@pytest_asyncio.fixture
async def redis_client(redis_url: str) -> AsyncGenerator[AsyncRedis, None]:
    client = AsyncRedis.from_url(redis_url)
    yield client
    await client.aclose()


def _unique_key(label: str) -> str:
    return f"{label}:{uuid.uuid4().hex}"


async def _pttl_ms(redis_client: AsyncRedis, key_prefix: str, key: str) -> int:
    return int(await redis_client.pttl(f"{key_prefix}{key}"))


def _assert_near_seconds(pttl_ms: int, expected_seconds: float, *, tolerance: float = 2.0) -> None:
    expected_ms = expected_seconds * 1000
    tolerance_ms = tolerance * 1000
    assert expected_ms - tolerance_ms <= pttl_ms <= expected_ms + tolerance_ms


def _bucket_config(algorithm: str) -> RateLimitConfig:
    return RateLimitConfig(
        algorithm=algorithm,  # type: ignore[arg-type]
        limit=1,
        period=BASE_TTL_SECONDS,
        burst_size=1,
    )


def _sliding_config(limit: int = 1) -> RateLimitConfig:
    return RateLimitConfig(
        algorithm="sliding_window",
        limit=limit,
        period=BASE_TTL_SECONDS,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["token_bucket", "leaky_bucket"])
async def test_bucket_redis_time_ttl_includes_future_anchor_gap(
    backend: RedisBackend,
    redis_client: AsyncRedis,
    algorithm: str,
) -> None:
    config = _bucket_config(algorithm)
    key = _unique_key(f"bucket:{algorithm}")
    future = time.time() + FUTURE_GAP_SECONDS
    try:
        await backend.check_and_increment(key, config, now=future)
        seeded_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(seeded_pttl, BASE_TTL_SECONDS)

        await backend.check_and_increment(key, config, now=None)
        pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(
            pttl,
            BASE_TTL_SECONDS + FUTURE_GAP_SECONDS,
            tolerance=3.0,
        )
    finally:
        await backend.reset(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["token_bucket", "leaky_bucket"])
async def test_bucket_injected_time_ttl_stays_at_base(
    backend: RedisBackend,
    redis_client: AsyncRedis,
    algorithm: str,
) -> None:
    config = _bucket_config(algorithm)
    key = _unique_key(f"bucket-injected:{algorithm}")
    future = time.time() + FUTURE_GAP_SECONDS
    try:
        await backend.check_and_increment(key, config, now=future)
        await backend.check_and_increment(key, config, now=time.time())
        pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(pttl, BASE_TTL_SECONDS)
    finally:
        await backend.reset(key)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "second_allowed"),
    [(1, False), (2, True)],
    ids=["denied_future_entry", "allowed_with_future_entry"],
)
async def test_sliding_window_redis_time_ttl_covers_future_entry(
    backend: RedisBackend,
    redis_client: AsyncRedis,
    limit: int,
    second_allowed: bool,
) -> None:
    config = _sliding_config(limit=limit)
    key = _unique_key("sliding:time")
    seq_key = f"{key}:seq"
    future = time.time() + FUTURE_GAP_SECONDS
    try:
        await backend.check_and_increment(key, config, now=future)
        seeded_window = await _pttl_ms(redis_client, backend.key_prefix, key)
        seeded_seq = await _pttl_ms(redis_client, backend.key_prefix, seq_key)
        _assert_near_seconds(seeded_window, BASE_TTL_SECONDS)
        _assert_near_seconds(seeded_seq, BASE_TTL_SECONDS)

        result = await backend.check_and_increment(key, config, now=None)
        assert result.allowed is second_allowed

        window_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        seq_pttl = await _pttl_ms(redis_client, backend.key_prefix, seq_key)
        expected = BASE_TTL_SECONDS + FUTURE_GAP_SECONDS
        _assert_near_seconds(window_pttl, expected, tolerance=3.0)
        _assert_near_seconds(seq_pttl, expected, tolerance=3.0)
        assert abs(window_pttl - seq_pttl) <= 1000
    finally:
        await backend.reset(key)
        await backend.reset(seq_key)


@pytest.mark.asyncio
async def test_sliding_window_injected_time_ttl_stays_at_base(
    backend: RedisBackend,
    redis_client: AsyncRedis,
) -> None:
    config = _sliding_config()
    key = _unique_key("sliding:injected")
    seq_key = f"{key}:seq"
    future = time.time() + FUTURE_GAP_SECONDS
    try:
        await backend.check_and_increment(key, config, now=future)
        await backend.check_and_increment(key, config, now=time.time())

        window_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        seq_pttl = await _pttl_ms(redis_client, backend.key_prefix, seq_key)
        _assert_near_seconds(window_pttl, BASE_TTL_SECONDS)
        _assert_near_seconds(seq_pttl, BASE_TTL_SECONDS)
        assert abs(window_pttl - seq_pttl) <= 1000
    finally:
        await backend.reset(key)
        await backend.reset(seq_key)


@pytest.mark.asyncio
async def test_sliding_window_redis_time_without_future_entry_keeps_base_ttl(
    backend: RedisBackend,
    redis_client: AsyncRedis,
) -> None:
    config = _sliding_config(limit=1)
    key = _unique_key("sliding:base")
    seq_key = f"{key}:seq"
    try:
        first = await backend.check_and_increment(key, config, now=None)
        assert first.allowed is True
        window_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        seq_pttl = await _pttl_ms(redis_client, backend.key_prefix, seq_key)
        _assert_near_seconds(window_pttl, BASE_TTL_SECONDS)
        _assert_near_seconds(seq_pttl, BASE_TTL_SECONDS)

        denied = await backend.check_and_increment(key, config, now=None)
        assert denied.allowed is False
        window_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        seq_pttl = await _pttl_ms(redis_client, backend.key_prefix, seq_key)
        _assert_near_seconds(window_pttl, BASE_TTL_SECONDS)
        _assert_near_seconds(seq_pttl, BASE_TTL_SECONDS)
    finally:
        await backend.reset(key)
        await backend.reset(seq_key)


@pytest.mark.asyncio
async def test_leaky_bucket_redis_time_ttl_retains_queue_drain_and_rollback_gap(
    backend: RedisBackend,
    redis_client: AsyncRedis,
) -> None:
    wide_config = RateLimitConfig(
        algorithm="leaky_bucket",
        limit=10,
        period=10,
        burst_size=10,
    )
    narrow_config = RateLimitConfig(
        algorithm="leaky_bucket",
        limit=1,
        period=10,
        burst_size=1,
    )
    key = _unique_key("leaky:drain-rollback")
    future = time.time() + FUTURE_GAP_SECONDS
    try:
        for _ in range(10):
            allowed = await backend.check_and_increment(key, wide_config, now=future)
            assert allowed.allowed is True

        seeded_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(seeded_pttl, 10.0)

        denied = await backend.check_and_increment(key, narrow_config, now=None)
        assert denied.allowed is False

        pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(pttl, 100.0 + FUTURE_GAP_SECONDS, tolerance=3.0)
    finally:
        await backend.reset(key)


@pytest.mark.asyncio
async def test_leaky_bucket_injected_time_ttl_stays_at_base_when_policy_shrinks(
    backend: RedisBackend,
    redis_client: AsyncRedis,
) -> None:
    wide_config = RateLimitConfig(
        algorithm="leaky_bucket",
        limit=10,
        period=10,
        burst_size=10,
    )
    narrow_config = RateLimitConfig(
        algorithm="leaky_bucket",
        limit=1,
        period=10,
        burst_size=1,
    )
    key = _unique_key("leaky:drain-injected")
    future = time.time() + FUTURE_GAP_SECONDS
    try:
        for _ in range(10):
            allowed = await backend.check_and_increment(key, wide_config, now=future)
            assert allowed.allowed is True

        denied = await backend.check_and_increment(key, narrow_config, now=time.time())
        assert denied.allowed is False

        pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(pttl, 10.0)
    finally:
        await backend.reset(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["token_bucket", "leaky_bucket"])
async def test_bucket_redis_time_preserves_existing_pttl_when_period_shortens(
    backend: RedisBackend,
    redis_client: AsyncRedis,
    algorithm: str,
) -> None:
    long_config = RateLimitConfig(
        algorithm=algorithm,  # type: ignore[arg-type]
        limit=1,
        period=60,
        burst_size=1,
    )
    short_config = _bucket_config(algorithm)
    key = _unique_key(f"bucket:preserve:{algorithm}")
    try:
        first = await backend.check_and_increment(key, long_config, now=None)
        assert first.allowed is True
        seeded_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(seeded_pttl, 60.0)

        denied = await backend.check_and_increment(key, short_config, now=None)
        assert denied.allowed is False
        pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(pttl, 60.0)
    finally:
        await backend.reset(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["token_bucket", "leaky_bucket"])
async def test_bucket_injected_time_uses_base_ttl_when_period_shortens(
    backend: RedisBackend,
    redis_client: AsyncRedis,
    algorithm: str,
) -> None:
    long_config = RateLimitConfig(
        algorithm=algorithm,  # type: ignore[arg-type]
        limit=1,
        period=60,
        burst_size=1,
    )
    short_config = _bucket_config(algorithm)
    key = _unique_key(f"bucket:shorten-injected:{algorithm}")
    try:
        first = await backend.check_and_increment(key, long_config, now=time.time())
        assert first.allowed is True
        seeded_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(seeded_pttl, 60.0)

        denied = await backend.check_and_increment(key, short_config, now=time.time())
        assert denied.allowed is False
        pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        _assert_near_seconds(pttl, BASE_TTL_SECONDS)
    finally:
        await backend.reset(key)


@pytest.mark.asyncio
async def test_sliding_window_redis_time_preserves_existing_pttl_independently(
    backend: RedisBackend,
    redis_client: AsyncRedis,
) -> None:
    long_config = RateLimitConfig(algorithm="sliding_window", limit=1, period=60)
    short_config = _sliding_config(limit=1)
    key = _unique_key("sliding:preserve")
    seq_key = f"{key}:seq"
    full_key = f"{backend.key_prefix}{key}"
    full_seq_key = f"{backend.key_prefix}{seq_key}"
    try:
        first = await backend.check_and_increment(key, long_config, now=None)
        assert first.allowed is True

        denied = await backend.check_and_increment(key, short_config, now=None)
        assert denied.allowed is False
        window_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        seq_pttl = await _pttl_ms(redis_client, backend.key_prefix, seq_key)
        _assert_near_seconds(window_pttl, 60.0)
        _assert_near_seconds(seq_pttl, 60.0)

        await redis_client.expire(full_key, 120)
        await redis_client.expire(full_seq_key, 30)
        await backend.check_and_increment(key, short_config, now=None)
        _assert_near_seconds(await _pttl_ms(redis_client, backend.key_prefix, key), 120.0)
        _assert_near_seconds(await _pttl_ms(redis_client, backend.key_prefix, seq_key), 30.0)

        await redis_client.expire(full_key, 30)
        await redis_client.expire(full_seq_key, 150)
        await backend.check_and_increment(key, short_config, now=None)
        _assert_near_seconds(await _pttl_ms(redis_client, backend.key_prefix, key), 30.0)
        _assert_near_seconds(await _pttl_ms(redis_client, backend.key_prefix, seq_key), 150.0)
    finally:
        await backend.reset(key)
        await backend.reset(seq_key)


@pytest.mark.asyncio
async def test_sliding_window_injected_time_uses_base_ttl_when_period_shortens(
    backend: RedisBackend,
    redis_client: AsyncRedis,
) -> None:
    long_config = RateLimitConfig(algorithm="sliding_window", limit=1, period=60)
    short_config = _sliding_config(limit=1)
    key = _unique_key("sliding:shorten-injected")
    seq_key = f"{key}:seq"
    try:
        first = await backend.check_and_increment(key, long_config, now=time.time())
        assert first.allowed is True

        denied = await backend.check_and_increment(key, short_config, now=time.time())
        assert denied.allowed is False
        window_pttl = await _pttl_ms(redis_client, backend.key_prefix, key)
        seq_pttl = await _pttl_ms(redis_client, backend.key_prefix, seq_key)
        _assert_near_seconds(window_pttl, BASE_TTL_SECONDS)
        _assert_near_seconds(seq_pttl, BASE_TTL_SECONDS)
    finally:
        await backend.reset(key)
        await backend.reset(seq_key)
