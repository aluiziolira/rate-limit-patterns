"""Unit tests for Redis backend (mocked)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from redis.exceptions import (
    AuthenticationError,
    AuthorizationError,
    ClusterCrossSlotError,
    NoScriptError,
    RedisError,
    ResponseError,
)
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
)
from redis.exceptions import (
    TimeoutError as RedisTimeoutError,
)

from rate_limit_patterns.backend.redis import RedisBackend
from rate_limit_patterns.exceptions import (
    RateLimitBackendConfigurationError,
    RateLimitBackendUnavailableError,
)
from rate_limit_patterns.models import RateLimitConfig

CLASSIFICATION_CASES = [
    (ResponseError("WRONGTYPE secret"), RateLimitBackendConfigurationError),
    (ResponseError("invalid Lua secret"), RateLimitBackendConfigurationError),
    (ClusterCrossSlotError(), RateLimitBackendConfigurationError),
    (RedisError("generic secret"), RateLimitBackendConfigurationError),
    (AuthenticationError("auth secret"), RateLimitBackendConfigurationError),
    (AuthorizationError("authz secret"), RateLimitBackendConfigurationError),
    (RedisConnectionError("down secret"), RateLimitBackendUnavailableError),
    (RedisTimeoutError("timeout secret"), RateLimitBackendUnavailableError),
]


class TestRedisBackendUnit:
    """Unit tests with mocked Redis."""

    @pytest.fixture
    def config(self) -> RateLimitConfig:
        """Create test configuration."""
        return RateLimitConfig(
            algorithm="token_bucket",
            limit=100,
            period=60,
            burst_size=200,
        )

    @pytest.mark.asyncio
    async def test_backend_loads_lua_scripts(self, mock_redis: MagicMock) -> None:
        """Backend loads Lua scripts on initialization."""
        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            await backend.initialize()

            assert mock_redis.script_load.called

    @pytest.mark.asyncio
    async def test_check_calls_evalsha(
        self, mock_redis: MagicMock, config: RateLimitConfig
    ) -> None:
        """check_and_increment uses evalsha for atomic operations."""
        mock_redis.evalsha = AsyncMock(return_value=[1, 199, 0, 1705680000, 1])

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            backend._script_shas = {"token_bucket": "fake_sha"}

            result = await backend.check_and_increment("user:123", config)

            assert mock_redis.evalsha.called
            assert result.allowed is True
            assert result.request_count == 1

    @pytest.mark.asyncio
    async def test_now_override_zero_is_passed_through(
        self, mock_redis: MagicMock, config: RateLimitConfig
    ) -> None:
        """Explicit now=0.0 is forwarded instead of using Redis time."""
        mock_redis.evalsha = AsyncMock(return_value=[1, 199, 0, 1705680000, 1])

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            backend._script_shas = {"token_bucket": "fake_sha"}

            await backend.check_and_increment("user:123", config, now=0.0)

            args = mock_redis.evalsha.call_args[0]
            assert args[-1] == 0.0

    @pytest.mark.asyncio
    async def test_injected_client_usage(
        self, mock_redis: MagicMock, config: RateLimitConfig
    ) -> None:
        """Injected Redis clients are used directly."""
        mock_redis.evalsha = AsyncMock(return_value=[1, 199, 0, 1705680000, 1])

        backend = RedisBackend(client=mock_redis)
        backend._script_shas = {"token_bucket": "fake_sha"}

        await backend.check_and_increment("user:123", config)

        assert mock_redis.evalsha.called

    @pytest.mark.asyncio
    async def test_sliding_window_uses_two_keys(self, mock_redis: MagicMock) -> None:
        """Sliding window uses window and sequence keys in evalsha."""
        mock_redis.evalsha = AsyncMock(return_value=[1, 2, 0, 1705680000, 1])

        config = RateLimitConfig(
            algorithm="sliding_window",
            limit=5,
            period=60,
        )

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost", key_prefix="rl:")
            backend._script_shas = {"sliding_window": "fake_sha"}

            await backend.check_and_increment("user:123", config)

            args = mock_redis.evalsha.call_args[0]
            assert args[1] == 2
            assert args[2] == "rl:user:123"
            assert args[3] == "rl:user:123:seq"

    @pytest.mark.asyncio
    async def test_cluster_mode_requires_hash_tag(self, mock_redis: MagicMock) -> None:
        """Cluster mode enforces hash tags for sliding window keys."""
        mock_redis.evalsha = AsyncMock(return_value=[1, 2, 0, 1705680000, 1])
        config = RateLimitConfig(
            algorithm="sliding_window",
            limit=5,
            period=60,
        )

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost", cluster_mode=True)
            backend._script_shas = {"sliding_window": "fake_sha"}

            with pytest.raises(RateLimitBackendConfigurationError):
                await backend.check_and_increment("user:123", config)

    @pytest.mark.asyncio
    async def test_cluster_mode_allows_tagged_keys(self, mock_redis: MagicMock) -> None:
        """Cluster mode accepts hash-tagged keys."""
        mock_redis.evalsha = AsyncMock(return_value=[1, 2, 0, 1705680000, 1])
        config = RateLimitConfig(
            algorithm="sliding_window",
            limit=5,
            period=60,
        )

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost", cluster_mode=True)
            backend._script_shas = {"sliding_window": "fake_sha"}

            await backend.check_and_increment("rate:{user}:window", config)

            assert mock_redis.evalsha.called

    @pytest.mark.asyncio
    async def test_initialize_is_idempotent(self, mock_redis: MagicMock) -> None:
        """initialize loads missing scripts even when client exists."""
        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            await backend.initialize()
            backend._script_shas.clear()
            await backend.initialize()

            assert mock_redis.script_load.called

    @pytest.mark.asyncio
    async def test_initialize_closes_owned_client_on_script_load_failure(
        self, mock_redis: MagicMock
    ) -> None:
        """URL-created clients are closed if script loading fails mid-initialize."""
        mock_redis.script_load = AsyncMock(side_effect=RedisConnectionError("load failed"))
        mock_redis.aclose = AsyncMock()

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")

            with pytest.raises(RateLimitBackendUnavailableError):
                await backend.initialize()

            mock_redis.aclose.assert_awaited()
            assert backend._redis is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fail_at", [0, 1, 2])
    @pytest.mark.parametrize("lazy", [False, True])
    async def test_initialize_closes_partial_owned_client_and_allows_retry(
        self, mock_redis: MagicMock, fail_at: int, lazy: bool
    ) -> None:
        outcomes = [f"sha-{i}" for i in range(fail_at)] + [RedisConnectionError("load failed")]
        mock_redis.script_load = AsyncMock(side_effect=outcomes)
        mock_redis.aclose = AsyncMock()
        with patch("rate_limit_patterns.backend.redis.Redis", return_value=mock_redis):
            backend = RedisBackend(url="redis://localhost")
            operation = (
                backend.check_and_increment(
                    "key", RateLimitConfig(algorithm="token_bucket", limit=1, period=1)
                )
                if lazy
                else backend.initialize()
            )
            with pytest.raises(RateLimitBackendUnavailableError):
                await operation
            mock_redis.aclose.assert_awaited_once()
            assert backend._redis is None
            assert backend._script_shas == {}
            mock_redis.script_load = AsyncMock(return_value="retry-sha")
            await backend.initialize()
            assert len(backend._script_shas) == 3

    @pytest.mark.asyncio
    async def test_waiting_initializer_uses_replacement_client(self) -> None:
        loading = asyncio.Event()
        fail = asyncio.Event()

        async def fail_load(script: str) -> str:
            loading.set()
            await fail.wait()
            raise RedisConnectionError("load failed")

        first = MagicMock(script_load=AsyncMock(side_effect=fail_load), aclose=AsyncMock())
        replacement = MagicMock(script_load=AsyncMock(return_value="sha"), aclose=AsyncMock())
        with patch("rate_limit_patterns.backend.redis.Redis", side_effect=[first, replacement]):
            backend = RedisBackend(url="redis://localhost")
            initial = asyncio.create_task(backend.initialize())
            await loading.wait()
            waiting = asyncio.create_task(backend.initialize())
            await asyncio.sleep(0)
            fail.set()
            results = await asyncio.gather(initial, waiting, return_exceptions=True)

        assert isinstance(results[0], RateLimitBackendUnavailableError)
        assert results[1] is None
        first.aclose.assert_awaited_once()
        first.script_load.assert_awaited_once()
        assert replacement.script_load.await_count == 3
        assert backend._redis is replacement

    @pytest.mark.asyncio
    async def test_cleanup_failure_preserves_initialization_error(
        self, mock_redis: MagicMock
    ) -> None:
        mock_redis.script_load = AsyncMock(side_effect=RedisConnectionError("load failed"))
        mock_redis.aclose = AsyncMock(side_effect=RuntimeError("close failed"))
        replacement = MagicMock(script_load=AsyncMock(return_value="sha"), aclose=AsyncMock())
        with patch(
            "rate_limit_patterns.backend.redis.Redis", side_effect=[mock_redis, replacement]
        ):
            backend = RedisBackend(url="redis://localhost")
            with pytest.raises(RateLimitBackendUnavailableError) as caught:
                await backend.initialize()
            assert any("close failed" in note for note in caught.value.__notes__)
            assert backend._redis is None
            await backend.close()
            mock_redis.aclose.assert_awaited_once()
            await backend.initialize()
            assert backend._redis is replacement
            assert replacement.script_load.await_count == 3

    @pytest.mark.asyncio
    async def test_initialize_keeps_injected_client_on_script_load_failure(
        self, mock_redis: MagicMock
    ) -> None:
        """Injected clients are not closed when script loading fails."""
        mock_redis.script_load = AsyncMock(side_effect=RedisConnectionError("load failed"))
        mock_redis.aclose = AsyncMock()

        backend = RedisBackend(client=mock_redis)

        with pytest.raises(RateLimitBackendUnavailableError):
            await backend.initialize()

        mock_redis.aclose.assert_not_called()
        assert backend._redis is mock_redis

    @pytest.mark.asyncio
    async def test_lazy_initialize_on_check(
        self, mock_redis: MagicMock, config: RateLimitConfig
    ) -> None:
        """check_and_increment lazily initializes scripts."""
        mock_redis.evalsha = AsyncMock(return_value=[1, 199, 0, 1705680000, 1])

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            backend.initialize = AsyncMock(  # type: ignore[method-assign]
                side_effect=lambda: backend._script_shas.update({"token_bucket": "fake_sha"})
            )

            await backend.check_and_increment("user:123", config)

            assert backend.initialize.called

    @pytest.mark.asyncio
    async def test_noscript_recovers(self, mock_redis: MagicMock, config: RateLimitConfig) -> None:
        """NOSCRIPT triggers reload and retry once."""
        mock_redis.evalsha = AsyncMock(
            side_effect=[
                NoScriptError("NOSCRIPT"),
                [1, 199, 0, 1705680000, 1],
            ]
        )

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            backend._script_shas = {"token_bucket": "stale_sha"}

            result = await backend.check_and_increment("user:123", config)

            assert result.allowed is True
            assert mock_redis.script_load.called
            assert mock_redis.evalsha.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "retry_error",
        [
            RedisConnectionError("down after reload"),
            RedisTimeoutError("timeout after reload"),
        ],
        ids=["connection", "timeout"],
    )
    async def test_noscript_retry_translates_errors(
        self,
        mock_redis: MagicMock,
        config: RateLimitConfig,
        retry_error: Exception,
    ) -> None:
        """Errors raised by the post-NOSCRIPT retry become backend-unavailable."""
        mock_redis.evalsha = AsyncMock(side_effect=[NoScriptError("NOSCRIPT"), retry_error])

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            backend._script_shas = {"token_bucket": "stale_sha"}

            with pytest.raises(RateLimitBackendUnavailableError):
                await backend.check_and_increment("user:123", config)

            assert mock_redis.script_load.called
            assert mock_redis.evalsha.call_count == 2

    @pytest.mark.asyncio
    async def test_timeout_translates_to_backend_error(
        self, mock_redis: MagicMock, config: RateLimitConfig
    ) -> None:
        """Redis timeouts translate to backend-unavailable error."""
        mock_redis.evalsha = AsyncMock(side_effect=RedisTimeoutError("timeout"))

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            backend._script_shas = {"token_bucket": "fake_sha"}

            with pytest.raises(RateLimitBackendUnavailableError):
                await backend.check_and_increment("user:123", config)

    @pytest.mark.asyncio
    async def test_connection_error_translates_to_backend_error(
        self, mock_redis: MagicMock, config: RateLimitConfig
    ) -> None:
        """Redis connection errors translate to backend-unavailable error."""
        mock_redis.evalsha = AsyncMock(side_effect=RedisConnectionError("down"))

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            backend._script_shas = {"token_bucket": "fake_sha"}

            with pytest.raises(RateLimitBackendUnavailableError):
                await backend.check_and_increment("user:123", config)

    @pytest.mark.asyncio
    async def test_socket_timeouts_passed_to_factory(self, mock_redis: MagicMock) -> None:
        """Socket timeout settings are passed to the Redis factory."""
        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ) as redis_factory:
            backend = RedisBackend(
                url="redis://localhost",
                socket_timeout=1.5,
                socket_connect_timeout=2.5,
            )
            await backend.initialize()

            redis_factory.assert_called_with(
                "redis://localhost",
                socket_timeout=1.5,
                socket_connect_timeout=2.5,
            )

    @pytest.mark.asyncio
    async def test_pool_settings_passed_to_factory(self, mock_redis: MagicMock) -> None:
        """Pool settings are passed to the Redis factory."""
        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ) as redis_factory:
            backend = RedisBackend(
                url="redis://localhost",
                max_connections=20,
                socket_keepalive=True,
                health_check_interval=30.0,
            )
            await backend.initialize()

            redis_factory.assert_called_with(
                "redis://localhost",
                max_connections=20,
                socket_keepalive=True,
                health_check_interval=30.0,
            )

    @pytest.mark.asyncio
    async def test_reset_deletes_key(self, mock_redis: MagicMock) -> None:
        """reset() deletes the Redis key."""
        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")

            await backend.reset("user:123")

            mock_redis.delete.assert_called_with("user:123")

    @pytest.mark.asyncio
    async def test_get_metrics_for_hash(self, mock_redis: MagicMock) -> None:
        """get_metrics returns hash-based metrics for token/leaky buckets."""
        mock_redis.type = AsyncMock(return_value=b"hash")
        mock_redis.hmget = AsyncMock(return_value=[b"5.0", b"1700.0", b"2.0", b"1600.0"])

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")

            metrics = await backend.get_metrics("user:123")

            assert metrics["storage_type"] == "hash"
            assert metrics["tokens"] == 5.0
            assert metrics["last_refill"] == 1700.0
            assert metrics["queue_size"] == 2.0
            assert metrics["last_leak"] == 1600.0

    @pytest.mark.asyncio
    async def test_get_metrics_for_zset(self, mock_redis: MagicMock) -> None:
        """get_metrics returns zset-based metrics for sliding window."""
        mock_redis.type = AsyncMock(return_value=b"zset")
        mock_redis.zcard = AsyncMock(return_value=2)
        mock_redis.zrange = AsyncMock(return_value=[("member", 1700000000000.0)])

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")

            metrics = await backend.get_metrics("user:123")

            assert metrics["storage_type"] == "zset"
            assert metrics["count"] == 2
            assert metrics["window_start"] == 1700000000.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("error", "expected"), CLASSIFICATION_CASES)
    async def test_classifies_errors(
        self,
        mock_redis: MagicMock,
        config: RateLimitConfig,
        error: Exception,
        expected: type[Exception],
    ) -> None:
        """Only genuine connection/timeout failures are backend-unavailable."""
        for name in ("evalsha", "delete", "type", "script_load"):
            getattr(mock_redis, name).side_effect = error
        backend = RedisBackend(client=mock_redis)
        backend._script_shas = {"token_bucket": "sha"}

        operations = (
            lambda: backend.check_and_increment("user:123", config),
            lambda: backend.reset("user:123"),
            lambda: backend.get_metrics("user:123"),
            backend.initialize,
        )
        for operation in operations:
            with pytest.raises(expected) as caught:
                await operation()
            assert caught.value.__cause__ is error
            assert "secret" not in str(caught.value)

        mock_redis.evalsha = AsyncMock(side_effect=NoScriptError("missing"))
        mock_redis.script_load = AsyncMock(side_effect=error)
        backend._script_shas = {"token_bucket": "stale_sha"}
        with pytest.raises(expected) as caught:
            await backend.check_and_increment("user:123", config)
        assert caught.value.__cause__ is error
        assert mock_redis.evalsha.call_count == 1

        mock_redis.evalsha = AsyncMock(side_effect=[NoScriptError("missing"), error])
        mock_redis.script_load = AsyncMock(return_value="new_sha")
        backend._script_shas = {"token_bucket": "stale_sha"}
        with pytest.raises(expected) as caught:
            await backend.check_and_increment("user:123", config)
        assert caught.value.__cause__ is error
        assert mock_redis.evalsha.call_count == 2
