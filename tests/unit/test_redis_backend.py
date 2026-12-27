"""Unit tests for Redis backend (mocked)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from redis.exceptions import (
    AuthenticationError,
    AuthorizationError,
    ClusterCrossSlotError,
    ClusterError,
    DataError,
    MaxConnectionsError,
    NoPermissionError,
    NoScriptError,
    ReadOnlyError,
    RedisClusterException,
    RedisError,
    ResponseError,
    SlotNotCoveredError,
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

_SECRET = "rl-test-secret"


def _cluster_with_cause(cause: BaseException) -> RedisClusterException:
    outer = RedisClusterException("cluster startup rl-test-secret")
    outer.__cause__ = cause
    return outer


def _cluster_with_implicit_context() -> RedisClusterException:
    outer = RedisClusterException("cluster command rl-test-secret")
    outer.__context__ = RedisConnectionError("socket rl-test-secret")
    outer.__suppress_context__ = False
    return outer


def _connection_with_context() -> RedisConnectionError:
    outer = RedisConnectionError("Error 111 connecting to rl-test-secret:6379. Connection refused.")
    outer.__context__ = ConnectionRefusedError("rl-test-secret")
    return outer


CLASSIFICATION_CASES: list[tuple[Callable[[], BaseException], type[Exception]]] = [
    (lambda: AuthenticationError(_SECRET), RateLimitBackendConfigurationError),
    (lambda: NoPermissionError(_SECRET), RateLimitBackendConfigurationError),
    (lambda: AuthorizationError(_SECRET), RateLimitBackendConfigurationError),
    (lambda: ClusterCrossSlotError(_SECRET), RateLimitBackendConfigurationError),
    (lambda: ResponseError("WRONGTYPE rl-test-secret"), RateLimitBackendConfigurationError),
    (
        lambda: ResponseError("Error compiling script (new function): rl-test-secret"),
        RateLimitBackendConfigurationError,
    ),
    (lambda: DataError(_SECRET), RateLimitBackendConfigurationError),
    (lambda: MaxConnectionsError(_SECRET), RateLimitBackendConfigurationError),
    (lambda: ReadOnlyError(_SECRET), RateLimitBackendUnavailableError),
    (_connection_with_context, RateLimitBackendUnavailableError),
    (lambda: RedisError("generic rl-test-secret"), RateLimitBackendUnavailableError),
    (lambda: RedisClusterException(_SECRET), RateLimitBackendConfigurationError),
    (lambda: SlotNotCoveredError(_SECRET), RateLimitBackendUnavailableError),
    (lambda: ClusterError("TTL exhausted rl-test-secret"), RateLimitBackendUnavailableError),
    (
        lambda: _cluster_with_cause(RedisConnectionError("socket rl-test-secret")),
        RateLimitBackendUnavailableError,
    ),
    (
        lambda: _cluster_with_cause(RedisTimeoutError("timeout rl-test-secret")),
        RateLimitBackendUnavailableError,
    ),
    (
        lambda: _cluster_with_cause(AuthenticationError(_SECRET)),
        RateLimitBackendConfigurationError,
    ),
    (_cluster_with_implicit_context, RateLimitBackendConfigurationError),
]

CLASSIFICATION_CASE_IDS = [
    "auth",
    "permission",
    "authorization",
    "typed-cross-slot",
    "wrongtype",
    "lua-compile",
    "data-error",
    "typed-capacity",
    "readonly",
    "refused",
    "bare-redis-error",
    "cluster-generic",
    "slot-not-covered",
    "cluster-ttl",
    "cluster-explicit-connection",
    "cluster-explicit-timeout",
    "cluster-explicit-auth",
    "cluster-implicit-only",
]


def _new_async_client(**overrides: AsyncMock) -> MagicMock:
    client = MagicMock()
    client.evalsha = AsyncMock()
    client.script_load = AsyncMock(return_value="sha")
    client.delete = AsyncMock()
    client.type = AsyncMock()
    client.hmget = AsyncMock()
    client.zcard = AsyncMock()
    client.zrange = AsyncMock()
    for name, mock in overrides.items():
        setattr(client, name, mock)
    return client


def _assert_translation(
    caught: pytest.ExceptionInfo[BaseException],
    expected: type[Exception],
    error: BaseException,
    action: str,
) -> None:
    assert type(caught.value) is expected
    assert caught.value.__cause__ is error
    assert str(caught.value).startswith(f"Failed to {action}. ")
    assert _SECRET not in str(caught.value)


def _connection_script_load_error() -> RedisConnectionError:
    return RedisConnectionError("load failed")


def _lua_script_load_error() -> ResponseError:
    return ResponseError(f"Error compiling script (new function): {_SECRET}")


def _wrapped_auth_script_load_error() -> RedisConnectionError:
    outer = RedisConnectionError(f"wrapper {_SECRET}")
    outer.__cause__ = AuthenticationError(_SECRET)
    return outer


INIT_ERROR_CASES = [
    pytest.param(
        _connection_script_load_error,
        RateLimitBackendUnavailableError,
        id="connection",
    ),
    pytest.param(
        _lua_script_load_error,
        RateLimitBackendConfigurationError,
        id="lua-compile",
    ),
    pytest.param(
        _wrapped_auth_script_load_error,
        RateLimitBackendConfigurationError,
        id="wrapped-auth",
    ),
]

CLOSE_ERROR_CASES = [
    pytest.param(
        lambda: NoPermissionError(f"acl {_SECRET}"),
        RateLimitBackendConfigurationError,
        id="permission",
    ),
    pytest.param(
        lambda: RedisConnectionError(f"down {_SECRET}"),
        RateLimitBackendUnavailableError,
        id="connection",
    ),
    pytest.param(
        lambda: ClusterError(f"TTL exhausted {_SECRET}"),
        RateLimitBackendUnavailableError,
        id="cluster-ttl",
    ),
    pytest.param(
        lambda: RedisClusterException(f"cluster command {_SECRET}"),
        RateLimitBackendConfigurationError,
        id="cluster-generic",
    ),
    pytest.param(
        lambda: SlotNotCoveredError(f"slot topology {_SECRET}"),
        RateLimitBackendUnavailableError,
        id="slot-not-covered",
    ),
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
    @pytest.mark.parametrize(
        ("error_factory", "expected"),
        INIT_ERROR_CASES,
    )
    async def test_initialize_closes_partial_owned_client_and_allows_retry(
        self,
        fail_at: int,
        lazy: bool,
        error_factory: Callable[[], BaseException],
        expected: type[Exception],
    ) -> None:
        error = error_factory()
        first_client = _new_async_client(
            script_load=AsyncMock(side_effect=[f"sha-{i}" for i in range(fail_at)] + [error]),
            aclose=AsyncMock(),
        )
        replacement = _new_async_client(
            script_load=AsyncMock(side_effect=["retry-sha-0", "retry-sha-1", "retry-sha-2"]),
            aclose=AsyncMock(),
        )
        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            side_effect=[first_client, replacement],
        ):
            backend = RedisBackend(url="redis://localhost")
            operation = (
                backend.check_and_increment(
                    "key", RateLimitConfig(algorithm="token_bucket", limit=1, period=1)
                )
                if lazy
                else backend.initialize()
            )
            with pytest.raises(expected) as caught:
                await operation
            assert type(caught.value) is expected
            assert caught.value.__cause__ is error
            assert _SECRET not in str(caught.value)
            first_client.aclose.assert_awaited_once()
            assert backend._redis is None
            assert backend._script_shas == {}
            first_client.evalsha.assert_not_awaited()
            await backend.initialize()
            assert backend._redis is replacement
            assert replacement.script_load.await_count == 3
            assert backend._script_shas == {
                "token_bucket": "retry-sha-0",
                "sliding_window": "retry-sha-1",
                "leaky_bucket": "retry-sha-2",
            }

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
    @pytest.mark.parametrize(
        ("error_factory", "expected"),
        [
            pytest.param(
                _connection_script_load_error,
                RateLimitBackendUnavailableError,
                id="connection",
            ),
            pytest.param(
                _lua_script_load_error,
                RateLimitBackendConfigurationError,
                id="lua-compile",
            ),
        ],
    )
    async def test_initialize_keeps_injected_client_on_script_load_failure(
        self,
        error_factory: Callable[[], BaseException],
        expected: type[Exception],
    ) -> None:
        """Injected clients are not closed when script loading fails."""
        mock_redis = _new_async_client(aclose=AsyncMock())
        error = error_factory()
        mock_redis.script_load = AsyncMock(side_effect=error)

        backend = RedisBackend(client=mock_redis)

        with pytest.raises(expected) as caught:
            await backend.initialize()

        assert type(caught.value) is expected
        assert caught.value.__cause__ is error
        assert _SECRET not in str(caught.value)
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
    async def test_noscript_recovers(self, mock_redis: MagicMock) -> None:
        """NOSCRIPT triggers reload and retry once."""
        config = RateLimitConfig(algorithm="token_bucket", limit=1, period=60, burst_size=1)
        mock_redis.evalsha = AsyncMock(
            side_effect=[
                NoScriptError("first miss"),
                [1, 1, 0, 1705680000, 1],
            ]
        )
        mock_redis.script_load = AsyncMock(side_effect=["new_token", "new_window", "new_leak"])

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            backend._script_shas = {"token_bucket": "stale_sha"}

            result = await backend.check_and_increment("user:123", config, now=1700000000.0)

        assert result.allowed is True
        assert mock_redis.script_load.await_count == 3
        assert mock_redis.evalsha.await_args_list == [
            call("stale_sha", 1, "user:123", 1, config.tokens_per_second, 1700000000.0),
            call("new_token", 1, "user:123", 1, config.tokens_per_second, 1700000000.0),
        ]
        assert backend._script_shas == {
            "token_bucket": "new_token",
            "sliding_window": "new_window",
            "leaky_bucket": "new_leak",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "retry_error",
        [
            RedisConnectionError("down after reload"),
            RedisTimeoutError("timeout after reload"),
            NoScriptError("rl-test-secret second miss"),
        ],
        ids=["connection", "timeout", "second-noscript"],
    )
    async def test_noscript_retry_translates_errors(
        self,
        mock_redis: MagicMock,
        retry_error: Exception,
    ) -> None:
        """Errors raised by the post-NOSCRIPT retry become backend-unavailable."""
        config = RateLimitConfig(algorithm="token_bucket", limit=1, period=60, burst_size=1)
        first = NoScriptError("first miss")
        mock_redis.evalsha = AsyncMock(side_effect=[first, retry_error])
        mock_redis.script_load = AsyncMock(side_effect=["new_token", "new_window", "new_leak"])

        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            return_value=mock_redis,
        ):
            backend = RedisBackend(url="redis://localhost")
            backend._script_shas = {"token_bucket": "stale_sha"}

            with pytest.raises(RateLimitBackendUnavailableError) as caught:
                await backend.check_and_increment("user:123", config, now=1700000000.0)

        assert caught.value.__cause__ is retry_error
        assert _SECRET not in str(caught.value)
        assert mock_redis.script_load.await_count == 3
        assert mock_redis.evalsha.await_args_list == [
            call("stale_sha", 1, "user:123", 1, config.tokens_per_second, 1700000000.0),
            call("new_token", 1, "user:123", 1, config.tokens_per_second, 1700000000.0),
        ]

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
    @pytest.mark.parametrize(
        ("make_error", "expected"), CLASSIFICATION_CASES, ids=CLASSIFICATION_CASE_IDS
    )
    async def test_classifies_errors(
        self,
        make_error: Callable[[], BaseException],
        expected: type[Exception],
    ) -> None:
        """Translate Redis failures consistently across backend operations."""
        config = RateLimitConfig(algorithm="token_bucket", limit=1, period=1, burst_size=1)

        error = make_error()
        client = _new_async_client(evalsha=AsyncMock(side_effect=error))
        backend = RedisBackend(client=client)
        backend._script_shas = {"token_bucket": "sha"}
        with pytest.raises(expected) as caught:
            await backend.check_and_increment("user:123", config)
        _assert_translation(caught, expected, error, "execute Redis EVALSHA")
        assert client.evalsha.await_count == 1
        assert client.evalsha.await_args.args[0] == "sha"

        error = make_error()
        client = _new_async_client(delete=AsyncMock(side_effect=error))
        backend = RedisBackend(client=client)
        with pytest.raises(expected) as caught:
            await backend.reset("user:123")
        _assert_translation(caught, expected, error, "reset Redis rate limit state")
        assert client.delete.await_count == 1
        assert client.delete.await_args.args == ("user:123",)

        error = make_error()
        client = _new_async_client(type=AsyncMock(side_effect=error))
        backend = RedisBackend(client=client)
        with pytest.raises(expected) as caught:
            await backend.get_metrics("user:123")
        _assert_translation(caught, expected, error, "read Redis rate limit metrics")
        assert client.type.await_count == 1
        assert client.type.await_args.args == ("user:123",)

        error = make_error()
        client = _new_async_client(script_load=AsyncMock(side_effect=error))
        backend = RedisBackend(client=client)
        with pytest.raises(expected) as caught:
            await backend.initialize()
        _assert_translation(caught, expected, error, "load Redis Lua scripts")
        assert client.script_load.await_count == 1

        error = make_error()
        client = _new_async_client(
            evalsha=AsyncMock(side_effect=NoScriptError("missing")),
            script_load=AsyncMock(side_effect=error),
        )
        backend = RedisBackend(client=client)
        backend._script_shas = {"token_bucket": "stale_sha"}
        with pytest.raises(expected) as caught:
            await backend.check_and_increment("user:123", config)
        _assert_translation(caught, expected, error, "reload Redis Lua scripts")
        assert client.evalsha.await_count == 1
        assert client.script_load.await_count == 1

        error = make_error()
        client = _new_async_client(
            evalsha=AsyncMock(side_effect=[NoScriptError("missing"), error]),
            script_load=AsyncMock(side_effect=["new_token", "new_window", "new_leak"]),
        )
        backend = RedisBackend(client=client)
        backend._script_shas = {"token_bucket": "stale_sha"}
        with pytest.raises(expected) as caught:
            await backend.check_and_increment("user:123", config)
        _assert_translation(caught, expected, error, "retry Redis EVALSHA after script reload")
        assert client.evalsha.await_count == 2
        assert client.script_load.await_count == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("make_error", "expected"),
        CLOSE_ERROR_CASES,
    )
    @pytest.mark.parametrize("closer_api", ["aclose", "close"])
    async def test_owned_close_translates_redis_errors(
        self,
        make_error: Callable[[], BaseException],
        expected: type[Exception],
        closer_api: str,
    ) -> None:
        error = make_error()
        names = (
            ["script_load", "aclose", "close"]
            if closer_api == "aclose"
            else ["script_load", "close"]
        )
        client = MagicMock(spec_set=names)
        client.script_load = AsyncMock(return_value="sha")
        if closer_api == "aclose":
            client.aclose = AsyncMock(side_effect=error)
            client.close = AsyncMock()
        else:
            client.close = AsyncMock(side_effect=error)

        with patch("rate_limit_patterns.backend.redis.Redis", return_value=client):
            backend = RedisBackend(url="redis://localhost")
            await backend.initialize()
            assert len(backend._script_shas) == 3
            with pytest.raises(expected) as caught:
                await backend.close()
            _assert_translation(caught, expected, error, "close Redis client")
            if closer_api == "aclose":
                client.aclose.assert_awaited_once()
                client.close.assert_not_awaited()
            else:
                client.close.assert_awaited_once()
            assert backend._redis is None
            assert backend._script_shas == {}
            await backend.close()
            if closer_api == "aclose":
                assert client.aclose.await_count == 1
            else:
                assert client.close.await_count == 1

    @pytest.mark.asyncio
    async def test_injected_cluster_close_is_noop(self) -> None:
        error = RedisClusterException("shutdown rl-test-secret")
        client = _new_async_client(
            aclose=AsyncMock(side_effect=error),
            close=AsyncMock(side_effect=error),
        )
        backend = RedisBackend(client=client)
        await backend.initialize()
        shas = dict(backend._script_shas)

        await backend.close()

        client.aclose.assert_not_awaited()
        client.close.assert_not_awaited()
        assert backend._redis is client
        assert backend._script_shas == shas

    @pytest.mark.asyncio
    async def test_owned_initialize_preserves_cluster_error_when_close_fails(self) -> None:
        load_error = RedisClusterException("load secret")
        close_error = SlotNotCoveredError("shutdown secret")
        first_client = _new_async_client(
            script_load=AsyncMock(side_effect=load_error),
            aclose=AsyncMock(side_effect=close_error),
        )
        replacement = _new_async_client(
            script_load=AsyncMock(side_effect=["token-sha", "window-sha", "leaky-sha"]),
            aclose=AsyncMock(),
        )
        with patch(
            "rate_limit_patterns.backend.redis.Redis",
            side_effect=[first_client, replacement],
        ):
            backend = RedisBackend(url="redis://localhost")
            with pytest.raises(RateLimitBackendConfigurationError) as caught:
                await backend.initialize()
            assert type(caught.value) is RateLimitBackendConfigurationError
            assert caught.value.__cause__ is load_error
            notes = " ".join(getattr(caught.value, "__notes__", ()))
            assert "RateLimitBackendUnavailableError" in notes
            assert "shutdown secret" not in notes
            first_client.aclose.assert_awaited_once()
            assert backend._redis is None
            assert backend._script_shas == {}
            await backend.initialize()
            assert backend._redis is replacement
            assert replacement.script_load.await_count == 3
            assert backend._script_shas == {
                "token_bucket": "token-sha",
                "sliding_window": "window-sha",
                "leaky_bucket": "leaky-sha",
            }
