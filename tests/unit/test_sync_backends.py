"""Unit tests for synchronous backends."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, call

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
from redis.exceptions import TimeoutError as RedisTimeoutError

from rate_limit_patterns.backend._redis_shared import LUA_SCRIPTS
from rate_limit_patterns.backend.sync import SyncLocalBackend, SyncRedisBackend, _LocalEntry
from rate_limit_patterns.exceptions import (
    RateLimitBackendConfigurationError,
    RateLimitBackendUnavailableError,
)
from rate_limit_patterns.limiter import SyncRateLimiter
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


def _new_sync_client(**overrides: MagicMock) -> MagicMock:
    client = MagicMock()
    client.evalsha = MagicMock()
    client.script_load = MagicMock(return_value="sha")
    client.delete = MagicMock()
    client.type = MagicMock()
    client.hmget = MagicMock()
    client.zcard = MagicMock()
    client.zrange = MagicMock()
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


def test_sync_failed_entry_preserves_error_when_cleanup_fails() -> None:
    init_error = RuntimeError("initialize failed")
    backend = MagicMock()
    backend.key_prefix = ""
    backend.initialize.side_effect = init_error
    backend.close.side_effect = RuntimeError("close failed")
    limiter = SyncRateLimiter(
        backend=backend, config=RateLimitConfig(algorithm="token_bucket", limit=1, period=1)
    )

    with pytest.raises(RuntimeError, match="initialize failed") as caught:
        with limiter:
            pytest.fail("failed entry must not execute the context body")

    assert caught.value is init_error
    assert any("close failed" in note for note in caught.value.__notes__)
    backend.close.assert_called_once_with()


def test_sync_local_backend_allows_and_resets() -> None:
    """SyncLocalBackend supports basic check and reset."""
    backend = SyncLocalBackend()
    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=100,
        period=60,
        burst_size=200,
    )

    backend.initialize()
    result = backend.check_and_increment("user:1", config)
    assert result.allowed is True
    backend.reset("user:1")
    result = backend.check_and_increment("user:1", config)
    assert result.remaining == 199
    backend.close()


def test_sync_local_close_without_thread_is_noop() -> None:
    """close() is safe before initialize()."""
    backend = SyncLocalBackend()

    backend.close()


def test_sync_local_initialize_idempotent() -> None:
    """initialize() returns early when thread already running."""
    backend = SyncLocalBackend()

    backend.initialize()
    first_thread = backend._cleanup_thread
    backend.initialize()
    second_thread = backend._cleanup_thread

    assert first_thread is second_thread
    backend.close()


def test_sync_local_unknown_algorithm_raises() -> None:
    """Unknown algorithms raise ValueError."""
    backend = SyncLocalBackend()
    config = RateLimitConfig(  # type: ignore[arg-type]
        algorithm="unknown",
        limit=1,
        period=1,
    )

    with pytest.raises(ValueError, match="Unknown algorithm"):
        backend.check_and_increment("user:1", config)


def test_sync_local_get_metrics_expired_entry_clears() -> None:
    """Expired entries are removed during metrics lookup."""
    backend = SyncLocalBackend()
    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=1,
        burst_size=1,
    )

    backend.check_and_increment("user:expired", config, now=time.time() - 3600)
    metrics = backend.get_metrics("user:expired")

    assert metrics == {}
    assert "user:expired" not in backend._state


def test_sync_local_update_cleanup_interval_ignores_non_positive() -> None:
    """Non-positive cleanup intervals are ignored."""
    backend = SyncLocalBackend()

    backend._update_cleanup_interval(0)

    assert backend._cleanup_interval is None


def test_sync_local_cleanup_expired_removes_keys() -> None:
    """cleanup_expired removes only expired keys."""
    backend = SyncLocalBackend()
    now_mono = time.monotonic()
    backend._state["expired"] = _LocalEntry(state={}, expires_at=now_mono - 1)
    backend._state["active"] = _LocalEntry(state={}, expires_at=now_mono + 10)

    backend._cleanup_expired(now_mono)

    assert "expired" not in backend._state
    assert "active" in backend._state


class _StopSequence:
    def __init__(self, sequence: list[bool]) -> None:
        self._values = iter(sequence)

    def is_set(self) -> bool:
        return next(self._values, True)


def test_sync_local_cleanup_loop_waits_without_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """cleanup loop waits for wakeup event when no interval is set."""
    backend = SyncLocalBackend()
    backend._cleanup_interval = None
    backend._stop_event = _StopSequence([False, True])  # type: ignore[assignment]

    waited: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        backend._wakeup_event,
        "wait",
        lambda *args, **kwargs: waited.append(args) or True,
    )
    cleared: list[bool] = []
    monkeypatch.setattr(
        backend._wakeup_event,
        "clear",
        lambda: cleared.append(True),
    )

    backend._cleanup_loop()

    assert waited
    assert cleared


def test_sync_local_cleanup_loop_runs_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """cleanup loop calls cleanup when interval elapses."""
    backend = SyncLocalBackend()
    backend._cleanup_interval = 0.01
    backend._stop_event = _StopSequence([False, False, True])  # type: ignore[assignment]

    monkeypatch.setattr(backend._wakeup_event, "wait", lambda timeout=None: False)
    called: list[bool] = []
    monkeypatch.setattr(backend, "_cleanup_expired", lambda _: called.append(True))

    backend._cleanup_loop()

    assert called


def test_sync_local_cleanup_loop_handles_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    """cleanup loop swallows transient exceptions."""
    backend = SyncLocalBackend()
    backend._cleanup_interval = 0.01
    backend._stop_event = _StopSequence([False, False, True])  # type: ignore[assignment]

    monkeypatch.setattr(backend._wakeup_event, "wait", lambda timeout=None: False)

    def _boom(_: float) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(backend, "_cleanup_expired", _boom)

    backend._cleanup_loop()


def test_sync_local_sliding_window_uses_period() -> None:
    """Sliding window TTL uses period seconds."""
    backend = SyncLocalBackend()
    config = RateLimitConfig(
        algorithm="sliding_window",
        limit=5,
        period=10,
    )

    ttl = backend._core._ttl_for(config)

    assert ttl == 10.0


def test_sync_local_now_and_reset_time_conversion() -> None:
    """_now and _to_wall_time behave deterministically with overrides."""
    backend = SyncLocalBackend()
    now_wall = time.time()
    now_mono, now_wall_result = backend._core.now(now_wall)

    assert now_wall_result == now_wall
    assert backend._core._to_wall_time(None, now_mono, now_wall_result) is None


def test_sync_rate_limiter_facade() -> None:
    """SyncRateLimiter delegates to backend and applies prefixes."""
    backend = SyncLocalBackend()
    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=10,
        period=60,
        burst_size=10,
    )

    with SyncRateLimiter(backend=backend, config=config, key_prefix="user:") as limiter:
        result = limiter.check("123")
        assert result.allowed is True


def test_sync_rate_limiter_closes_on_failed_enter() -> None:
    """Failed __enter__ still closes backends that started initialize."""

    class FailingInitSyncBackend:
        def __init__(self) -> None:
            self.initialized = False
            self.closed = False

        def initialize(self) -> None:
            self.initialized = True
            raise RuntimeError("initialize failed")

        def close(self) -> None:
            self.closed = True

        def check_and_increment(
            self, key: str, config: RateLimitConfig, *, now: float | None = None
        ) -> Any:
            raise NotImplementedError

        def reset(self, key: str) -> None:
            raise NotImplementedError

        def get_metrics(self, key: str) -> dict[str, Any]:
            raise NotImplementedError

    backend = FailingInitSyncBackend()
    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=1,
        burst_size=1,
    )
    limiter = SyncRateLimiter(backend=backend, config=config)

    with pytest.raises(RuntimeError, match="initialize failed"):
        with limiter:
            pass

    assert backend.initialized is True
    assert backend.closed is True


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
def test_sync_redis_context_manager_closes_client_on_script_load_failure(
    error_factory: Callable[[], BaseException],
    expected: type[Exception],
) -> None:
    """Injected sync Redis clients are closed when script load fails in __enter__."""
    error = error_factory()
    mock_redis = MagicMock()
    mock_redis.script_load.side_effect = error

    backend = SyncRedisBackend(client=mock_redis)
    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=1,
        burst_size=1,
    )
    limiter = SyncRateLimiter(backend=backend, config=config)

    with pytest.raises(expected) as caught:
        with limiter:
            pytest.fail("failed entry must not execute the context body")

    assert type(caught.value) is expected
    assert caught.value.__cause__ is error
    assert _SECRET not in str(caught.value)
    mock_redis.close.assert_called_once_with()


def test_sync_redis_backend_uses_evalsha() -> None:
    """SyncRedisBackend uses evalsha on the provided client."""
    mock_redis = MagicMock()
    mock_redis.evalsha.return_value = [1, 199, 0, 1705680000, 1]

    backend = SyncRedisBackend(client=mock_redis)
    backend._script_shas = {"token_bucket": "fake_sha"}

    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=100,
        period=60,
        burst_size=200,
    )

    result = backend.check_and_increment("user:123", config)

    assert result.allowed is True
    assert mock_redis.evalsha.called


def test_sync_redis_sliding_window_uses_two_keys() -> None:
    """Sliding window passes window and sequence keys to evalsha."""
    mock_redis = MagicMock()
    mock_redis.evalsha.return_value = [1, 2, 0, 1705680000, 1]

    backend = SyncRedisBackend(client=mock_redis, key_prefix="rl:")
    backend._script_shas = {"sliding_window": "fake_sha"}

    config = RateLimitConfig(
        algorithm="sliding_window",
        limit=5,
        period=60,
    )

    backend.check_and_increment("user:123", config)

    args = mock_redis.evalsha.call_args[0]
    assert args[1] == 2
    assert args[2] == "rl:user:123"
    assert args[3] == "rl:user:123:seq"


def test_sync_redis_initialize_loads_scripts() -> None:
    """initialize loads and caches Lua scripts."""
    mock_redis = MagicMock()
    mock_redis.script_load.return_value = "sha"

    backend = SyncRedisBackend(client=mock_redis)
    backend.initialize()

    assert mock_redis.script_load.call_count == 3
    assert "token_bucket" in backend._script_shas


def test_sync_redis_initialize_raises_on_error() -> None:
    """initialize translates RedisError into backend error."""
    mock_redis = MagicMock()
    mock_redis.script_load.side_effect = RedisConnectionError("boom")

    backend = SyncRedisBackend(client=mock_redis)

    with pytest.raises(RateLimitBackendUnavailableError):
        backend.initialize()


@pytest.mark.parametrize("fail_at", [1, 2])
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
def test_sync_redis_initialize_completes_partial_cache_on_retry(
    fail_at: int,
    error_factory: Callable[[], BaseException],
    expected: type[Exception],
) -> None:
    error = error_factory()
    client = MagicMock()
    client.script_load.side_effect = [f"sha-{i}" for i in range(fail_at)] + [error]
    backend = SyncRedisBackend(client=client)

    with pytest.raises(expected) as caught:
        backend.initialize()

    assert type(caught.value) is expected
    assert caught.value.__cause__ is error
    assert _SECRET not in str(caught.value)
    assert set(backend._script_shas) == set(LUA_SCRIPTS[:fail_at])
    client.close.assert_not_called()

    client.script_load.reset_mock(side_effect=True)
    client.script_load.return_value = "retry-sha"
    backend.initialize()

    assert client.script_load.call_count == 3 - fail_at
    assert set(backend._script_shas) == {"token_bucket", "sliding_window", "leaky_bucket"}


def test_sync_redis_check_unsupported_algorithm_raises() -> None:
    """Unsupported algorithms are rejected."""
    mock_redis = MagicMock()
    backend = SyncRedisBackend(client=mock_redis)
    config = RateLimitConfig(  # type: ignore[arg-type]
        algorithm="unknown",
        limit=1,
        period=1,
    )

    with pytest.raises(RateLimitBackendConfigurationError):
        backend.check_and_increment("user:1", config)


def test_sync_redis_check_raises_when_sha_missing_after_initialize() -> None:
    """Missing script SHA after initialize raises configuration error."""
    mock_redis = MagicMock()
    backend = SyncRedisBackend(client=mock_redis)

    backend.initialize = MagicMock()  # type: ignore[method-assign]

    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=1,
        burst_size=1,
    )

    with pytest.raises(RateLimitBackendConfigurationError):
        backend.check_and_increment("user:1", config)

    assert backend.initialize.called


def test_sync_redis_retry_after_none_when_zero() -> None:
    """retry_after is None when Redis reports 0 seconds."""
    mock_redis = MagicMock()
    mock_redis.evalsha.return_value = [0, 0, 0, 1700000000, 0]

    backend = SyncRedisBackend(client=mock_redis)
    backend._script_shas = {"token_bucket": "sha"}

    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=1,
        burst_size=1,
    )

    result = backend.check_and_increment("user:1", config)

    assert result.allowed is False
    assert result.retry_after is None


def test_sync_redis_evalsha_recovers_from_noscript() -> None:
    """NOSCRIPT triggers reload and retry."""
    mock_redis = MagicMock()
    mock_redis.evalsha.side_effect = [
        NoScriptError("first miss"),
        [1, 1, 0, 1705680000, 1],
    ]
    mock_redis.script_load.side_effect = ["new_token", "new_window", "new_leak"]

    backend = SyncRedisBackend(client=mock_redis)
    backend._script_shas = {"token_bucket": "stale_sha"}

    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=60,
        burst_size=1,
    )

    result = backend.check_and_increment("user:123", config, now=1700000000.0)

    assert result.allowed is True
    assert mock_redis.script_load.call_count == 3
    assert mock_redis.evalsha.call_args_list == [
        call("stale_sha", 1, "user:123", 1, config.tokens_per_second, 1700000000.0),
        call("new_token", 1, "user:123", 1, config.tokens_per_second, 1700000000.0),
    ]
    assert backend._script_shas == {
        "token_bucket": "new_token",
        "sliding_window": "new_window",
        "leaky_bucket": "new_leak",
    }


@pytest.mark.parametrize(
    "retry_error",
    [
        RedisConnectionError("down after reload"),
        RedisTimeoutError("timeout after reload"),
        NoScriptError("rl-test-secret second miss"),
    ],
    ids=["connection", "timeout", "second-noscript"],
)
def test_sync_redis_noscript_retry_translates_errors(retry_error: Exception) -> None:
    """Errors raised by the post-NOSCRIPT retry become backend-unavailable."""
    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=60,
        burst_size=1,
    )
    first = NoScriptError("first miss")
    mock_redis = MagicMock()
    mock_redis.evalsha.side_effect = [first, retry_error]
    mock_redis.script_load.side_effect = ["new_token", "new_window", "new_leak"]

    backend = SyncRedisBackend(client=mock_redis)
    backend._script_shas = {"token_bucket": "stale_sha"}

    with pytest.raises(RateLimitBackendUnavailableError) as caught:
        backend.check_and_increment("user:123", config, now=1700000000.0)

    assert caught.value.__cause__ is retry_error
    assert _SECRET not in str(caught.value)
    assert mock_redis.script_load.call_count == 3
    assert mock_redis.evalsha.call_args_list == [
        call("stale_sha", 1, "user:123", 1, config.tokens_per_second, 1700000000.0),
        call("new_token", 1, "user:123", 1, config.tokens_per_second, 1700000000.0),
    ]


def test_sync_redis_evalsha_translates_connection_errors() -> None:
    """Connection errors are mapped to backend-unavailable errors."""
    mock_redis = MagicMock()
    mock_redis.evalsha.side_effect = RedisConnectionError("down")

    backend = SyncRedisBackend(client=mock_redis)
    backend._script_shas = {"token_bucket": "sha"}

    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=1,
        burst_size=1,
    )

    with pytest.raises(RateLimitBackendUnavailableError):
        backend.check_and_increment("user:1", config)


def test_sync_redis_evalsha_translates_timeout_errors() -> None:
    """Timeout errors are mapped to backend-unavailable errors."""
    mock_redis = MagicMock()
    mock_redis.evalsha.side_effect = RedisTimeoutError("timeout")

    backend = SyncRedisBackend(client=mock_redis)
    backend._script_shas = {"token_bucket": "sha"}

    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=1,
        burst_size=1,
    )

    with pytest.raises(RateLimitBackendUnavailableError):
        backend.check_and_increment("user:1", config)


def test_sync_redis_reload_scripts_error() -> None:
    """Reloading scripts propagates Redis errors."""
    mock_redis = MagicMock()
    mock_redis.script_load.side_effect = RedisConnectionError("boom")

    backend = SyncRedisBackend(client=mock_redis)

    with pytest.raises(RateLimitBackendUnavailableError):
        backend._reload_scripts()


def test_sync_redis_reset_raises_on_error() -> None:
    """reset translates delete errors."""
    mock_redis = MagicMock()
    mock_redis.delete.side_effect = RedisConnectionError("boom")

    backend = SyncRedisBackend(client=mock_redis)

    with pytest.raises(RateLimitBackendUnavailableError):
        backend.reset("user:1")


def test_sync_redis_get_metrics_none_returns_empty() -> None:
    """get_metrics returns empty dict for missing keys."""
    mock_redis = MagicMock()
    mock_redis.type.return_value = b"none"

    backend = SyncRedisBackend(client=mock_redis)

    assert backend.get_metrics("user:1") == {}


def test_sync_redis_get_metrics_hash() -> None:
    """get_metrics parses hash state."""
    mock_redis = MagicMock()
    mock_redis.type.return_value = b"hash"
    mock_redis.hmget.return_value = [b"5.0", b"1700.0", b"2.0", b"1600.0"]

    backend = SyncRedisBackend(client=mock_redis)

    metrics = backend.get_metrics("user:1")

    assert metrics["storage_type"] == "hash"
    assert metrics["tokens"] == 5.0


def test_sync_redis_get_metrics_zset() -> None:
    """get_metrics parses zset state."""
    mock_redis = MagicMock()
    mock_redis.type.return_value = b"zset"
    mock_redis.zcard.return_value = 1
    mock_redis.zrange.return_value = [("member", 1700000000000.0)]

    backend = SyncRedisBackend(client=mock_redis)

    metrics = backend.get_metrics("user:1")

    assert metrics["storage_type"] == "zset"
    assert metrics["count"] == 1
    assert metrics["window_start"] == 1700000000.0


def test_sync_redis_get_metrics_other_type() -> None:
    """get_metrics returns storage type for unknown key types."""
    mock_redis = MagicMock()
    mock_redis.type.return_value = "stream"

    backend = SyncRedisBackend(client=mock_redis)

    metrics = backend.get_metrics("user:1")

    assert metrics["storage_type"] == "stream"


@pytest.mark.parametrize(
    ("method", "exception_source"),
    [
        ("type", "type"),
        ("hmget", "hash"),
        ("zcard", "zset"),
        ("zrange", "zset_range"),
    ],
)
def test_sync_redis_get_metrics_errors(method: str, exception_source: str) -> None:
    """get_metrics translates Redis errors for each branch."""
    mock_redis = MagicMock()
    if exception_source == "type":
        mock_redis.type.side_effect = RedisConnectionError("boom")
    elif exception_source == "hash":
        mock_redis.type.return_value = b"hash"
        mock_redis.hmget.side_effect = RedisConnectionError("boom")
    elif exception_source == "zset":
        mock_redis.type.return_value = b"zset"
        mock_redis.zcard.side_effect = RedisConnectionError("boom")
    else:
        mock_redis.type.return_value = b"zset"
        mock_redis.zcard.return_value = 1
        mock_redis.zrange.side_effect = RedisConnectionError("boom")

    backend = SyncRedisBackend(client=mock_redis)

    with pytest.raises(RateLimitBackendUnavailableError):
        backend.get_metrics("user:1")


def test_sync_redis_prefix_and_close() -> None:
    """Prefixing applies to keys and close() delegates to client."""
    mock_redis = MagicMock()
    mock_redis.evalsha.return_value = [1, 1, 0, 1700000000, 1]

    backend = SyncRedisBackend(client=mock_redis, key_prefix="rl:")
    backend._script_shas = {"token_bucket": "sha"}

    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=1,
        burst_size=1,
    )

    backend.check_and_increment("user:1", config)
    backend.reset("user:1")
    backend.close()

    assert backend.key_prefix == "rl:"
    mock_redis.delete.assert_called_with("rl:user:1")
    mock_redis.close.assert_called_once()


@pytest.mark.parametrize(
    ("make_error", "expected"), CLASSIFICATION_CASES, ids=CLASSIFICATION_CASE_IDS
)
def test_sync_redis_classifies_errors(
    make_error: Callable[[], BaseException],
    expected: type[Exception],
) -> None:
    """Translate Redis failures consistently across backend operations."""
    config = RateLimitConfig(algorithm="token_bucket", limit=1, period=1, burst_size=1)

    error = make_error()
    client = _new_sync_client(evalsha=MagicMock(side_effect=error))
    backend = SyncRedisBackend(client=client)
    backend._script_shas = {"token_bucket": "sha"}
    with pytest.raises(expected) as caught:
        backend.check_and_increment("user:1", config)
    _assert_translation(caught, expected, error, "execute Redis EVALSHA")
    assert client.evalsha.call_count == 1
    assert client.evalsha.call_args.args[0] == "sha"

    error = make_error()
    client = _new_sync_client(delete=MagicMock(side_effect=error))
    backend = SyncRedisBackend(client=client)
    with pytest.raises(expected) as caught:
        backend.reset("user:1")
    _assert_translation(caught, expected, error, "reset Redis rate limit state")
    assert client.delete.call_count == 1
    assert client.delete.call_args.args == ("user:1",)

    error = make_error()
    client = _new_sync_client(type=MagicMock(side_effect=error))
    backend = SyncRedisBackend(client=client)
    with pytest.raises(expected) as caught:
        backend.get_metrics("user:1")
    _assert_translation(caught, expected, error, "read Redis rate limit metrics")
    assert client.type.call_count == 1
    assert client.type.call_args.args == ("user:1",)

    error = make_error()
    client = _new_sync_client(script_load=MagicMock(side_effect=error))
    backend = SyncRedisBackend(client=client)
    with pytest.raises(expected) as caught:
        backend.initialize()
    _assert_translation(caught, expected, error, "load Redis Lua scripts")
    assert client.script_load.call_count == 1

    error = make_error()
    client = _new_sync_client(
        evalsha=MagicMock(side_effect=NoScriptError("missing")),
        script_load=MagicMock(side_effect=error),
    )
    backend = SyncRedisBackend(client=client)
    backend._script_shas = {"token_bucket": "stale_sha"}
    with pytest.raises(expected) as caught:
        backend.check_and_increment("user:1", config)
    _assert_translation(caught, expected, error, "reload Redis Lua scripts")
    assert client.evalsha.call_count == 1
    assert client.script_load.call_count == 1

    error = make_error()
    client = _new_sync_client(
        evalsha=MagicMock(side_effect=[NoScriptError("missing"), error]),
        script_load=MagicMock(side_effect=["new_token", "new_window", "new_leak"]),
    )
    backend = SyncRedisBackend(client=client)
    backend._script_shas = {"token_bucket": "stale_sha"}
    with pytest.raises(expected) as caught:
        backend.check_and_increment("user:1", config)
    _assert_translation(caught, expected, error, "retry Redis EVALSHA after script reload")
    assert client.evalsha.call_count == 2
    assert client.script_load.call_count == 3


@pytest.mark.parametrize(("make_error", "expected"), CLOSE_ERROR_CASES)
def test_sync_redis_close_translates_redis_errors(
    make_error: Callable[[], BaseException],
    expected: type[Exception],
) -> None:
    error = make_error()
    client = MagicMock()
    client.close.side_effect = error
    backend = SyncRedisBackend(client=client)
    backend._script_shas = {"token_bucket": "sha"}

    with pytest.raises(expected) as caught:
        backend.close()

    _assert_translation(caught, expected, error, "close Redis client")
    client.close.assert_called_once_with()
    assert backend._redis is client
    assert backend._script_shas == {"token_bucket": "sha"}


def test_sync_redis_failed_entry_preserves_cluster_error_when_close_fails() -> None:
    load_error = RedisClusterException("load secret")
    close_error = SlotNotCoveredError("shutdown secret")
    client = MagicMock()
    client.script_load.side_effect = load_error
    client.close.side_effect = close_error
    backend = SyncRedisBackend(client=client)
    config = RateLimitConfig(
        algorithm="token_bucket",
        limit=1,
        period=1,
        burst_size=1,
    )
    limiter = SyncRateLimiter(backend=backend, config=config)

    with pytest.raises(RateLimitBackendConfigurationError) as caught:
        with limiter:
            pytest.fail("failed entry must not execute the context body")

    assert type(caught.value) is RateLimitBackendConfigurationError
    assert caught.value.__cause__ is load_error
    notes = " ".join(getattr(caught.value, "__notes__", ()))
    assert "RateLimitBackendUnavailableError" in notes
    assert "shutdown secret" not in notes
    client.close.assert_called_once_with()
